"""Bills to the client (Estimation > Bills): the consultant's / client's own Excel bill is the format.

The workbook is read once when it is uploaded (read_format) into a small model: every cell in the sheets'
used area with its value or formula and its look, merged cells, column widths, row heights, the print
area and the pictures (logo, stamps, signatures). Each month only the typed cells change - the % done on
each line, the bill no., the issue date, payments, authority fees. The formulas are worked out here exactly
as Excel does (calculate), and the bill comes out as the same workbook (write_xlsx: the original file with
only those cells changed and every formula's figure filled in, pictures and formatting untouched), or as a
printed page / PDF drawn from the same model.

Standard library and openpyxl only (nothing to install on the server).
"""
import base64
import datetime as _dt
import io
import os
import tempfile
import math
import re
import zipfile
from decimal import Decimal, ROUND_HALF_UP, ROUND_UP, ROUND_DOWN, ROUND_CEILING, ROUND_FLOOR
from xml.etree import ElementTree as ET

import openpyxl
from openpyxl.utils import get_column_letter, column_index_from_string

EPOCH = _dt.datetime(1899, 12, 30)
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
      "xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing",
      "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}


class BillError(Exception):
    pass


# ============================================================================ reading the format

def _serial(v):
    if isinstance(v, _dt.datetime):
        return (v - EPOCH).total_seconds() / 86400.0
    if isinstance(v, _dt.date):
        return float((_dt.datetime(v.year, v.month, v.day) - EPOCH).days)
    if isinstance(v, _dt.time):
        return (v.hour * 3600 + v.minute * 60 + v.second) / 86400.0
    return v


THEME = []          # the workbook's theme colours, read per file (lt1, dk1, lt2, dk2, accent1-6, hlink, folHlink)


def _theme_colors(z):
    names = ["lt1", "dk1", "lt2", "dk2", "accent1", "accent2", "accent3", "accent4", "accent5", "accent6", "hlink", "folHlink"]
    out = ["FFFFFF", "000000", "EEECE1", "1F497D", "4F81BD", "C0504D", "9BBB59", "8064A2", "4BACC6", "F79646", "0000FF", "800080"]
    try:
        tpath = next(n for n in z.namelist() if n.startswith("xl/theme/") and n.endswith(".xml"))
        root = ET.fromstring(z.read(tpath))
        cs = root.find(".//a:clrScheme", NS)
        found = {}
        for el in list(cs):
            tag = el.tag.split("}")[-1]
            ch = list(el)[0] if list(el) else None
            if ch is None:
                continue
            val = ch.get("lastClr") or ch.get("val")
            if val:
                found[tag] = val[-6:]
        order = {"lt1": found.get("lt1"), "dk1": found.get("dk1"), "lt2": found.get("lt2"), "dk2": found.get("dk2")}
        for i, n in enumerate(names):
            v = order.get(n) or found.get(n)
            if v:
                out[i] = v
    except Exception:
        pass
    return out


def _tint(hexs, t):
    try:
        r, g, b = (int(hexs[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return hexs
    import colorsys
    h, l, s_ = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    l = l * (1 + t) if t < 0 else l * (1 - t) + t
    r, g, b = colorsys.hls_to_rgb(h, max(0, min(1, l)), s_)
    return "%02X%02X%02X" % (round(r * 255), round(g * 255), round(b * 255))


def _color(c):
    """A cell colour as RRGGBB: plain, theme (with its tint) or the old palette; "" for automatic."""
    try:
        if c is None:
            return ""
        t = getattr(c, "type", None)
        if t == "rgb" and isinstance(c.rgb, str) and c.rgb:
            return c.rgb[-6:].upper()
        if t == "theme" and THEME:
            i = int(c.theme)
            base = THEME[i] if 0 <= i < len(THEME) else "000000"
            return _tint(base, float(c.tint or 0)).upper()
        if t == "indexed":
            from openpyxl.styles.colors import COLOR_INDEX
            i = int(c.indexed)
            if i in (64, 65):
                return ""
            return COLOR_INDEX[i][-6:].upper() if 0 <= i < len(COLOR_INDEX) else ""
    except Exception:
        return ""
    return ""


def _style(cell):
    f, al, b, fl = cell.font, cell.alignment, cell.border, cell.fill
    fill = ""
    try:
        if fl is not None and fl.fill_type == "solid":
            fill = _color(fl.fgColor) or _color(fl.start_color)
            if fill.upper() in ("FFFFFF",):
                fill = ""
    except Exception:
        fill = ""
    bd = []
    for side in (b.left, b.right, b.top, b.bottom):
        st = side.style if side is not None else None
        bd.append({"thin": 1, "hair": 1, "dotted": 1, "dashed": 1, "medium": 2, "mediumDashed": 2, "thick": 3, "double": 3}.get(st or "", 0))
    return {"b": bool(f.b), "i": bool(f.i), "u": bool(f.u), "sz": float(f.sz or 11), "fc": _color(f.color), "fill": fill,
            "ha": al.horizontal or "", "va": al.vertical or "", "wrap": bool(al.wrap_text), "ind": int(al.indent or 0),
            "bd": bd, "nf": cell.number_format or "General", "font": (f.name or "")}


def _rng(ref):
    """'A1:F40' or "'IPA'!$A$1:$F$40" -> (r1, c1, r2, c2)."""
    if not ref:
        return None
    ref = str(ref).split(",")[0]
    ref = ref.split("!")[-1].replace("$", "")
    m = re.match(r"([A-Z]{1,3})(\d+)(?::([A-Z]{1,3})(\d+))?$", ref)
    if not m:
        return None
    c1, r1 = column_index_from_string(m.group(1)), int(m.group(2))
    c2, r2 = (column_index_from_string(m.group(3)), int(m.group(4))) if m.group(3) else (c1, r1)
    return (min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2))


def _sheet_paths(z):
    """sheet name -> its xml path inside the xlsx; also the drawing of each sheet."""
    wbx = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    rmap = {r.get("Id"): r.get("Target") for r in rels.findall("rel:Relationship", NS)}
    out = {}
    for s in wbx.findall("m:sheets/m:sheet", NS):
        t = rmap.get(s.get("{%s}id" % NS["r"]), "")
        t = t.lstrip("/")
        out[s.get("name")] = t if t.startswith("xl/") else "xl/" + t
    return out


def _images(z, sheet_xml):
    """The pictures on a sheet: [{c, r, dx, dy, c2, r2, dx2, dy2, data, ext}] (0-based cells, EMU offsets)."""
    out = []
    folder, base = sheet_xml.rsplit("/", 1)
    rels_path = f"{folder}/_rels/{base}.rels"
    if rels_path not in z.namelist():
        return out
    rels = ET.fromstring(z.read(rels_path))
    for r in rels.findall("rel:Relationship", NS):
        if not r.get("Type", "").endswith("/drawing"):
            continue
        dpath = _join(folder, r.get("Target"))
        if dpath not in z.namelist():
            continue
        dfolder, dbase = dpath.rsplit("/", 1)
        drels_path = f"{dfolder}/_rels/{dbase}.rels"
        drels = {}
        if drels_path in z.namelist():
            for x in ET.fromstring(z.read(drels_path)).findall("rel:Relationship", NS):
                drels[x.get("Id")] = _join(dfolder, x.get("Target"))
        d = ET.fromstring(z.read(dpath))
        ai = -1
        for anc in list(d):
            tag = anc.tag.split("}")[-1]
            if tag not in ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor"):
                continue
            ai += 1                                         # the anchor's place in the drawing (for a signature swapped in)
            blip = anc.find(".//a:blip", NS)
            if blip is None:
                continue
            emb = blip.get("{%s}embed" % NS["r"])
            ipath = drels.get(emb)
            if not ipath or ipath not in z.namelist():
                continue
            fr = anc.find("xdr:from", NS)
            g = lambda e, k: int(float(e.find("xdr:" + k, NS).text)) if e is not None and e.find("xdr:" + k, NS) is not None else 0
            item = {"c": g(fr, "col"), "r": g(fr, "row"), "dx": g(fr, "colOff"), "dy": g(fr, "rowOff"),
                    "ext": ipath.rsplit(".", 1)[-1].lower(), "data": base64.b64encode(z.read(ipath)).decode(),
                    "drawing": dpath, "anchor": ai}
            to = anc.find("xdr:to", NS)
            if to is not None:
                item.update({"c2": g(to, "col"), "r2": g(to, "row"), "dx2": g(to, "colOff"), "dy2": g(to, "rowOff")})
            else:
                ext = anc.find("xdr:ext", NS)
                item.update({"cx": int(ext.get("cx", 0)) if ext is not None else 0, "cy": int(ext.get("cy", 0)) if ext is not None else 0})
            out.append(item)
    return out


def _join(folder, target):
    if target.startswith("/"):
        return target.lstrip("/")
    parts = folder.split("/")
    for t in target.split("/"):
        if t == "..":
            parts.pop()
        elif t and t != ".":
            parts.append(t)
    return "/".join(parts)


def _hf(part):
    try:
        return (part.text or "") if part is not None else ""
    except Exception:
        return ""


def parse_hf(t):
    """An Excel header/footer string -> its left / centre / right parts (&L &C &R; text before any is centre)."""
    out, cur, buf, i = {}, "c", "", 0
    while i < len(t):
        if t[i] == "&" and i + 1 < len(t) and t[i + 1] in "LCR":
            if buf:
                out[cur] = out.get(cur, "") + buf
            cur, buf = t[i + 1].lower(), ""
            i += 2
            continue
        buf += t[i]; i += 1
    if buf:
        out[cur] = out.get(cur, "") + buf
    return {k: v for k, v in out.items() if v.strip()}


def print_setup(ws, xml=""):
    """How the consultant set the sheet to print: paper, orientation, scale or fit-to-page, margins, centring,
    rows repeated at the top of each page, manual page breaks, header and footer."""
    ps, pm = ws.page_setup, ws.page_margins
    try:
        fit = bool(ws.sheet_properties.pageSetUpPr and ws.sheet_properties.pageSetUpPr.fitToPage)
    except Exception:
        fit = False
    titles = None
    try:
        t = ws.print_title_rows
        if t:
            m = re.match(r"^\$?(\d+):\$?(\d+)$", str(t).split(",")[0].strip())
            if m:
                titles = [int(m.group(1)), int(m.group(2))]
    except Exception:
        titles = None
    def num(v, d=None):
        try:
            return float(v) if v is not None else d
        except (TypeError, ValueError):
            return d
    out = {"paper": int(ps.paperSize) if ps.paperSize else 9, "landscape": ps.orientation == "landscape",
           "fit": fit, "fw": int(ps.fitToWidth) if ps.fitToWidth is not None else None, "fh": int(ps.fitToHeight) if ps.fitToHeight is not None else None,
           "scale": int(ps.scale) if ps.scale else 100,
           "m": [num(pm.left, .7), num(pm.right, .7), num(pm.top, .75), num(pm.bottom, .75), num(pm.header, .3), num(pm.footer, .3)],
           "hc": bool(ws.print_options.horizontalCentered), "vc": bool(ws.print_options.verticalCentered),
           "titles": titles, "breaks": sorted(int(b.id) for b in ws.row_breaks.brk if b.id),
           "hf": {}}
    import html as _h
    for tag, pre in (("oddHeader", "h"), ("oddFooter", "f")):
        m = re.search(rf"<{tag}>(.*?)</{tag}>", xml or "", re.S)
        if m:
            for k, v in parse_hf(_h.unescape(m.group(1))).items():
                if not FILE_HF.search(v):                 # the file / sheet name is Excel's own, not for the client
                    out["hf"][pre + k] = v
    return out


def add_print(model, data):
    """Formats read before the print set-up was kept: read it now from the stored workbook."""
    if all("print" in s for s in model.get("sheets", [])):
        return model
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
        for s in model["sheets"]:
            if "print" not in s and s["name"] in wb.sheetnames:
                s["print"] = print_setup(wb[s["name"]])            # (formats re-read in full now: see MODEL_VERSION)
    except Exception:
        pass
    return model


def shown_rows(model, sheet, inputs):
    """Rows hidden in the format that are shown this month: a spare row of the previous-payments table once it
    is filled. Nothing else is unhidden - a hidden % line stays hidden even though its Previous % is rolled on."""
    out = set()
    inp = (inputs or {}).get(sheet, {})
    for p in (model.get("map") or {}).get("payments", []):
        if p["sheet"] != sheet:
            continue
        keys = list(p["cols"].values())             # the bill named, a date or the amount: the line is in use
        for r in range(p["head_row"] + 1, p["total_row"]):
            if any(inp.get(f"{r},{c}") not in (None, "") for c in keys):
                out.add(r)
    return out


def _col_n(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def slim(data: bytes) -> bytes:
    """The same workbook without the empty formatted cells far to the right of everything (a sheet formatted out
    to column XFD holds half a million of them, and reading those took a minute). Only for reading the format -
    the workbook kept and sent out is the original."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        paths = _sheet_paths(z)
        wbx = z.read("xl/workbook.xml").decode("utf-8", "ignore")
        order = [m.group(1) for m in re.finditer(r'<sheet\b[^>]*\bname="([^"]*)"', wbx)]
        pa_col = {}
        for m in re.finditer(r'<definedName[^>]*name="_xlnm.Print_Area"[^>]*localSheetId="(\d+)"[^>]*>([^<]*)</definedName>', wbx):
            cols = [_col_n(c) for c in re.findall(r"\$?([A-Z]{1,3})\$?\d+", m.group(2))]
            i = int(m.group(1))
            if cols and i < len(order):
                pa_col[order[i]] = max(cols)
        bypath = {v: k for k, v in paths.items()}
    except Exception:
        return data
    out = io.BytesIO()
    zo = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    cell_re = re.compile(r'<c r="([A-Z]{1,3})(\d+)"[^>]*/>')
    for it in z.infolist():
        raw = z.read(it.filename)
        if it.filename in bypath and len(raw) > 2_000_000:
            x = raw.decode("utf-8", "ignore")
            used = [_col_n(m.group(1)) for m in re.finditer(r'<c r="([A-Z]{1,3})\d+"[^>]*>', x) if not m.group(0).endswith("/>")]
            bound = max(used + [pa_col.get(bypath[it.filename], 0), 1]) + 2
            x = cell_re.sub(lambda m: "" if _col_n(m.group(1)) > bound else m.group(0), x)
            raw = x.encode("utf-8")
        zo.writestr(it, raw)
    zo.close()
    return out.getvalue()


def _xls_precision_shown(data: bytes) -> bool:
    """Excel's "Set precision as displayed" in an old .xls (the PRECISION record = 0): every formula result is
    rounded to what its cell shows before anything else uses it."""
    try:
        import struct
        import xlrd.compdoc as _cd
        doc = _cd.CompDoc(data)
        st = doc.get_named_stream("Workbook") or doc.get_named_stream("Book")
        pos = 0
        while st and pos + 4 <= len(st):
            t, ln = struct.unpack("<HH", st[pos:pos + 4])
            if t == 0x000E and ln >= 2:
                return struct.unpack("<H", st[pos + 4:pos + 6])[0] == 0
            if t == 0x000A and pos > 0:              # end of the workbook globals
                return False
            pos += 4 + ln
    except Exception:
        pass
    return False


def _set_precision_shown(xlsx: bytes) -> bytes:
    """Write fullPrecision="0" (precision as displayed) into the workbook - LibreOffice drops it on the way across."""
    zin = zipfile.ZipFile(io.BytesIO(xlsx))
    out = io.BytesIO()
    zo = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    for it in zin.infolist():
        raw = zin.read(it.filename)
        if it.filename == "xl/workbook.xml":
            x = raw.decode("utf-8")
            if "<calcPr" in x:
                x = re.sub(r"<calcPr([^>]*?)/>", lambda m: "<calcPr" + re.sub(r'\sfullPrecision="[^"]*"', "", m.group(1)) + ' fullPrecision="0"/>', x, count=1)
            else:
                x = x.replace("</workbook>", '<calcPr fullPrecision="0"/></workbook>')
            raw = x.encode("utf-8")
        zo.writestr(it, raw)
    zo.close()
    return out.getvalue()


def _soffice():
    """LibreOffice - by PATH, or where the packages put it (a service often runs with a short PATH)."""
    import shutil
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name, path=(os.environ.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin:/snap/bin:/opt/libreoffice/program"))
        if p:
            return p
    for p in ("/usr/lib/libreoffice/program/soffice", "/opt/libreoffice/program/soffice", "/usr/bin/soffice", "/usr/bin/libreoffice", "/snap/bin/libreoffice"):
        if os.path.exists(p):
            return p
    import glob
    hits = sorted(glob.glob("/opt/libreoffice*/program/soffice"))
    return hits[-1] if hits else ""


def xls_to_xlsx(data: bytes) -> bytes:
    """An old-format Excel bill (.xls) -> .xlsx, converted on the server with LibreOffice (formulas, layout and
    formatting kept), so the bill can be uploaded as it is instead of being re-saved in Excel first."""
    import subprocess
    exe = _soffice()
    if not exe:
        raise BillError("This is the old Excel format (.xls) and the server cannot convert it yet. Open it in Excel and save it as "
                        ".xlsx (File > Save As > Excel Workbook), then upload that.")
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "bill.xls")
        with open(src, "wb") as f:
            f.write(data)
        try:
            r = subprocess.run([exe, "--headless", "--norestore", f"-env:UserInstallation=file://{d}/lo", "--convert-to", "xlsx",
                                "--outdir", d, src], capture_output=True, timeout=150,
                               env={**os.environ, "HOME": d, "PATH": os.environ.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"})
        except subprocess.TimeoutExpired:
            raise BillError("Converting the .xls took too long. Save it as .xlsx in Excel and upload that.")
        except OSError as ex:
            print("xls convert:", ex)
            raise BillError("The server could not start LibreOffice to convert the .xls. Save it as .xlsx in Excel and upload that.")
        out = os.path.join(d, "bill.xlsx")
        if not os.path.exists(out) or os.path.getsize(out) == 0:
            print("xls convert failed:", r.returncode, r.stdout[-300:], r.stderr[-500:])
            raise BillError("That .xls file could not be converted. Open it in Excel, save it as .xlsx and upload that.")
        with open(out, "rb") as f:
            x = f.read()
    return _set_precision_shown(x) if _xls_precision_shown(data) else x


def read_format(data: bytes, filename: str = ""):
    """The uploaded bill -> the model kept for the project (JSON-able)."""
    if not (filename.lower().endswith(".xls") or data[:4] == b"\xd0\xcf\x11\xe0"):
        data = slim(data)
    if filename.lower().endswith(".xls") or data[:4] == b"\xd0\xcf\x11\xe0":
        raise BillError("This is the old Excel format (.xls). Open it in Excel and save it as .xlsx (File > Save As > Excel Workbook), then upload that.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
        wbv = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    except Exception:
        raise BillError("That file could not be opened as an Excel workbook (.xlsx).")
    paths = _sheet_paths(z)
    THEME[:] = _theme_colors(z)
    blank = {"b": False, "i": False, "u": False, "sz": 11.0, "fc": "", "fill": "", "ha": "", "va": "", "wrap": False, "ind": 0,
             "bd": [0, 0, 0, 0], "nf": "General", "font": ""}
    styles, skey = [blank], {repr(sorted(blank.items())): 0}       # style 0: a blank cell (no borders, no fill)
    sheets = []
    for ws in wb.worksheets:
        wv = wbv[ws.title]
        pa = _rng(ws.print_area) if ws.print_area else None
        # the used area: cells with something in them (a sheet formatted out to column XFD is not 16,000 columns)
        maxr = maxc = 0
        for (r, c), cell in ws._cells.items():
            if cell.value is not None and cell.value != "":
                maxr, maxc = max(maxr, r), max(maxc, c)
        if pa:
            maxr, maxc = max(maxr, pa[2]), max(maxc, pa[3])
        maxc = min(maxc, 60)
        cells = {}
        for (r, c), cell in ws._cells.items():
            if r > maxr or c > maxc:
                continue
            v = cell.value
            st = _style(cell)
            k = repr(sorted(st.items()))
            if k not in skey:
                skey[k] = len(styles); styles.append(st)
            sid = skey[k]
            if v is None or v == "":
                if sid and (any(st["bd"]) or st["fill"]):
                    cells[f"{r},{c}"] = {"s": sid}
                continue
            item = {"s": sid}
            if isinstance(v, str) and v.startswith("="):
                item["f"] = v[1:]
                cv = wv.cell(r, c).value
                item["x"] = _serial(cv)          # Excel's own figure when the file was saved (to check against)
            elif hasattr(v, "text") and type(v).__name__ in ("ArrayFormula", "DataTableFormula"):
                item["f"] = str(getattr(v, "text", "") or "").lstrip("=")
                item["x"] = _serial(wv.cell(r, c).value)
            else:
                item["v"] = _serial(v)
            cells[f"{r},{c}"] = item
        # the sheet's own default column width / row height (not Excel's 8.43 / 15 when the sheet sets others)
        try:
            dcw = float(ws.sheet_format.defaultColWidth) if ws.sheet_format.defaultColWidth else (float(ws.sheet_format.baseColWidth) + 0.43 if ws.sheet_format.baseColWidth else 8.43)
        except (TypeError, ValueError):
            dcw = 8.43
        try:
            drh = float(ws.sheet_format.defaultRowHeight) if ws.sheet_format.defaultRowHeight else 15.0
        except (TypeError, ValueError):
            drh = 15.0
        colw = {}
        for c in range(1, maxc + 1):
            d = ws.column_dimensions.get(get_column_letter(c))
            colw[c] = round(float(d.width), 2) if d is not None and d.width else dcw
            if d is not None and d.hidden:
                colw[c] = 0
        # column ranges defined as min..max
        for key, d in ws.column_dimensions.items():
            if d.min and d.max and d.max > d.min:
                for c in range(d.min, min(d.max, maxc) + 1):
                    colw[c] = 0 if d.hidden else (round(float(d.width), 2) if d.width else colw.get(c, dcw))
        rowh, hidden_rows = {}, []
        for r in range(1, maxr + 1):
            d = ws.row_dimensions.get(r)
            if d is not None:
                if d.hidden:
                    hidden_rows.append(r)
                if d.height:
                    rowh[r] = round(float(d.height), 2)
        merges = [list(_rng(str(m)) or ()) for m in ws.merged_cells.ranges]
        try:
            fit = bool(ws.sheet_properties.pageSetUpPr and ws.sheet_properties.pageSetUpPr.fitToPage)
        except Exception:
            fit = False
        sheets.append({"name": ws.title, "visible": ws.sheet_state == "visible", "print_area": list(pa) if pa else [1, 1, maxr, maxc],
                       "maxr": maxr, "maxc": maxc, "cells": cells, "colw": colw, "rowh": rowh, "hidden_rows": hidden_rows, "dcw": dcw, "drh": drh,
                       "merges": [m for m in merges if m], "fit": fit,
                       "landscape": (ws.page_setup.orientation == "landscape"), "print": print_setup(ws, z.read(paths[ws.title]).decode("utf-8", "ignore") if paths.get(ws.title) in z.namelist() else ""),
                       "images": _images(z, paths.get(ws.title, "")) if paths.get(ws.title) in z.namelist() else []})
    model = {"sheets": sheets, "styles": styles, "filename": filename, "mv": MODEL_VERSION}
    try:
        if re.search(r'<calcPr[^>]*\sfullPrecision="(0|false)"', z.read("xl/workbook.xml").decode("utf-8", "ignore")):
            model["precision_shown"] = True        # Excel's "Set precision as displayed" - the engine rounds the same way
    except KeyError:
        pass
    model["map"] = find_inputs(model)
    if not model.get("precision_shown"):
        recover_precision_shown(model)          # the setting lost on the way (an .xls converted elsewhere)
    return model


# ============================================================================ the formula engine

class Err(object):
    __slots__ = ("code",)

    def __init__(self, code):
        self.code = code

    def __repr__(self):
        return self.code


DIV0, VALUE, NAME, REF, NA = Err("#DIV/0!"), Err("#VALUE!"), Err("#NAME?"), Err("#REF!"), Err("#N/A")
NUM_ = Err("#NUM!")

TOKEN = re.compile(r"""
  (?P<ws>\s+)
| (?P<str>"(?:[^"]|"")*")
| (?P<err>\#(?:DIV/0!|VALUE!|REF!|NAME\?|N/A|NUM!|NULL!))
| (?P<colref>(?:(?:'(?:[^']|'')+'|[A-Za-z0-9_\.]+)!)?\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}(?![A-Za-z0-9_(]))
| (?P<ref>(?:'(?:[^']|'')+'|[A-Za-z0-9_\.]+)?!?\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?)
| (?P<sheetref>(?:'(?:[^']|'')+'|[A-Za-z0-9_\.]+)!\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?)
| (?P<num>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)
| (?P<func>[A-Za-z_][A-Za-z0-9_\.]*(?=\())
| (?P<bool>TRUE|FALSE)
| (?P<op><>|<=|>=|[-+*/^&=<>%(),:;])
""", re.X)


def _tokens(f):
    out, i = [], 0
    while i < len(f):
        m = TOKEN.match(f, i)
        if not m:
            raise BillError(f"Cannot read the formula ={f}")
        i = m.end()
        k = m.lastgroup
        if k == "ws":
            continue
        t = m.group(k)
        if k == "ref":
            # a bare word followed by ! belongs to the sheet; "A1" alone is a ref; "SUM" alone is not
            if "!" not in t and not re.match(r"\$?[A-Za-z]{1,3}\$?\d+(:\$?[A-Za-z]{1,3}\$?\d+)?$", t):
                raise BillError(f"Cannot read the formula ={f}")
        if k == "sheetref":
            k = "ref"
        if k == "colref":                                # a whole column (SUM(E:E)): rows 1 to the last
            sh_, _, rng_ = t.rpartition("!")
            a_, b_ = rng_.split(":")
            t = (sh_ + "!" if sh_ else "") + f"{a_}1:{b_}1048576"
            k = "ref"
        out.append((k, t))
    return out


def _split_ref(t):
    sheet = None
    if "!" in t:
        sheet, t = t.rsplit("!", 1)
        if sheet.startswith("'"):
            sheet = sheet[1:-1].replace("''", "'")
    t = t.replace("$", "").upper()
    if ":" in t:
        a, b = t.split(":")
    else:
        a = b = t
    ma, mb = re.match(r"([A-Z]+)(\d+)", a), re.match(r"([A-Z]+)(\d+)", b)
    c1, r1, c2, r2 = column_index_from_string(ma.group(1)), int(ma.group(2)), column_index_from_string(mb.group(1)), int(mb.group(2))
    return sheet, min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2), (":" in t)


class _P(object):
    """Excel formula -> a tree: ("n", 1.5) ("s", "x") ("b", True) ("e", Err) ("ref", sheet, r1, c1, r2, c2, isrange)
    ("neg", x) ("pct", x) ("bin", op, a, b) ("fn", NAME, [args])."""

    def __init__(self, toks, sheet):
        self.t, self.i, self.sheet = toks, 0, sheet

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self, val=None):
        k, v = self.peek()
        if val is not None and v != val:
            raise BillError(f"Formula: expected {val}")
        self.i += 1
        return k, v

    def expr(self):
        a = self.concat()
        while self.peek()[1] in ("=", "<>", "<", ">", "<=", ">="):
            op = self.take()[1]; a = ("bin", op, a, self.concat())
        return a

    def concat(self):
        a = self.add()
        while self.peek()[1] == "&":
            self.take(); a = ("bin", "&", a, self.add())
        return a

    def add(self):
        a = self.mul()
        while self.peek()[1] in ("+", "-"):
            op = self.take()[1]; a = ("bin", op, a, self.mul())
        return a

    def mul(self):
        a = self.pow()
        while self.peek()[1] in ("*", "/"):
            op = self.take()[1]; a = ("bin", op, a, self.pow())
        return a

    def pow(self):
        a = self.unary()
        while self.peek()[1] == "^":
            self.take(); a = ("bin", "^", a, self.unary())
        return a

    def unary(self):
        k, v = self.peek()
        if v == "-":
            self.take(); return ("neg", self.unary())
        if v == "+":
            self.take(); return self.unary()
        return self.postfix()

    def postfix(self):
        a = self.primary()
        while self.peek()[1] == "%":
            self.take(); a = ("pct", a)
        return a

    def primary(self):
        k, v = self.take()
        if k == "num":
            return ("n", float(v))
        if k == "str":
            return ("s", v[1:-1].replace('""', '"'))
        if k == "bool":
            return ("b", v.upper() == "TRUE")
        if k == "err":
            return ("e", Err(v))
        if k == "ref":
            sh, r1, c1, r2, c2, isr = _split_ref(v)
            return ("ref", sh or self.sheet, r1, c1, r2, c2, isr)
        if k == "func":
            name = v.upper().replace("_XLFN.", "").replace("_XLWS.", "")
            self.take("(")
            args = []
            if self.peek()[1] == ")":
                self.take(); return ("fn", name, args)
            while True:
                if self.peek()[1] in (",", ";"):
                    args.append(("none",))
                else:
                    args.append(self.expr())
                k2, v2 = self.take()
                if v2 == ")":
                    break
                if v2 not in (",", ";"):
                    raise BillError("Formula: expected , or )")
                if self.peek()[1] == ")":
                    args.append(("none",)); self.take(); break
            return ("fn", name, args)
        if v == "(":
            a = self.expr(); self.take(")"); return a
        raise BillError(f"Formula: unexpected {v}")


def parse_formula(f, sheet):
    p = _P(_tokens(f), sheet)
    tree = p.expr()
    if p.i != len(p.t):
        raise BillError(f"Cannot read the formula ={f}")
    return tree


def _num(v):
    if isinstance(v, Err):
        return v
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if s == "":
            return 0.0
        try:
            return float(s[:-1]) / 100 if s.endswith("%") else float(s)
        except ValueError:
            return VALUE
    return VALUE


def general(v):
    """A number as Excel's General format writes it (for & and CONCAT)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e15:
            return str(int(v))
        s = f"{v:.15g}"
        if "e" in s:
            s = f"{v:.10G}"
        return s
    return str(v)


def _x15(x):
    """Excel keeps 15 significant digits: 322993.07999999996 is 322993.08 to it."""
    try:
        return float(f"{float(x):.15g}")
    except (TypeError, ValueError):
        return x


def _round(x, n, mode):
    if isinstance(x, Err):
        return x
    if isinstance(n, Err):
        return n
    d = Decimal(repr(_x15(float(x))))
    q = Decimal(1).scaleb(-int(n)) if int(n) >= 0 else Decimal(10) ** (-int(n))
    if int(n) >= 0:
        return float(d.quantize(q, rounding=mode))
    return float((d / q).quantize(Decimal(1), rounding=mode) * q)


def _crit_ok(x, crit):
    """Excel's SUMIF / COUNTIF test: 5, ">=5", "<>x", "=x", "Ab*" (wildcards), case-insensitive."""
    if isinstance(crit, (int, float)) and not isinstance(crit, bool):
        return isinstance(x, (int, float)) and not isinstance(x, bool) and float(x) == float(crit)
    t = general(crit)
    m = re.match(r"^(<=|>=|<>|<|>|=)?(.*)$", t, re.S)
    op, val = m.group(1) or "=", m.group(2)
    try:
        num = float(val.replace(",", ""))
    except ValueError:
        num = None
    if num is not None and op in ("<", ">", "<=", ">=", "=", "<>") and isinstance(x, (int, float)) and not isinstance(x, bool):
        xv = float(x)
        return {"=": xv == num, "<>": xv != num, "<": xv < num, ">": xv > num, "<=": xv <= num, ">=": xv >= num}[op]
    xs = "" if x is None else general(x)
    if op in ("=", "<>"):
        if val == "" and op == "=":
            return xs == ""
        pat = "^" + re.escape(val).replace(r"\*", ".*").replace(r"\?", ".") + "$"
        hit = re.match(pat, xs, re.I | re.S) is not None
        return hit if op == "=" else not hit
    if num is None:
        a, b = xs.lower(), val.lower()
        return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
    return False


def _lookup(vals, key, mode):
    """MATCH / VLOOKUP: mode 0 exact (wildcards for text), 1 the largest <= key (sorted up), -1 the smallest >= key."""
    def same(a, b):
        if isinstance(a, str) and isinstance(b, str):
            return re.match("^" + re.escape(b).replace(r"\*", ".*").replace(r"\?", ".") + "$", a, re.I | re.S) is not None
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
            return float(a) == float(b)
        return a == b
    if mode == 0:
        return next((i for i, v in enumerate(vals) if same(v, key)), None)
    best = None
    for i, v in enumerate(vals):
        if v in (None, ""):
            continue
        try:
            ok = (v <= key) if mode == 1 else (v >= key)
        except TypeError:
            continue
        if ok:
            best = i
        elif mode == 1:
            break
    return best


def _nf_decimals(nf):
    """Decimals a number format shows, or None when it does not fix them (General, text, scientific, dates)."""
    f = (nf or "").split(";")[0]
    f = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.', "", f)
    if not f or f.lower() == "general" or "@" in f or re.search(r"[eE][+-]", f) or re.search(r"[dmyhs]", f, re.I):
        return None
    if not re.search(r"[0#?]", f):
        return None
    m = re.search(r"\.([0#?]+)", f)
    n = len(m.group(1)) if m else 0
    return n + 2 * f.count("%")


class Book(object):
    """Works out the formulas of a model, with the typed cells changed (inputs: {sheet: {"r,c": value}})."""

    def __init__(self, model, inputs=None):
        self.model = model
        self.by_name = {s["name"]: s for s in model["sheets"]}
        self.lower = {s["name"].strip().lower(): s["name"] for s in model["sheets"]}
        self.inputs = inputs or {}
        self.memo, self.busy, self.trees, self.circ = {}, set(), {}, set()
        self.stack = []                          # the cells being worked out, in order (to find just the loop's cells)

    def sheet(self, name):
        if name in self.by_name:
            return name
        return self.lower.get((name or "").strip().lower())

    def raw(self, sheet, r, c):
        """('v', value) | ('f', formula) | None"""
        k = f"{r},{c}"
        inp = self.inputs.get(sheet)
        if inp is not None and k in inp and not k.startswith("_"):
            v = inp[k]
            if isinstance(v, str) and v.startswith("="):
                return ("f", v[1:])
            return ("v", v)
        cell = self.by_name[sheet]["cells"].get(k)
        if not cell:
            return None
        if "f" in cell:
            return ("f", cell["f"])
        return ("v", cell.get("v"))

    def value(self, sheet, r, c):
        sheet = self.sheet(sheet)
        if sheet is None:
            return REF
        key = (sheet, r, c)
        if key in self.memo:
            return self.memo[key]
        raw = self.raw(sheet, r, c)
        if raw is None:
            v = None
        elif raw[0] == "v":
            v = raw[1]
        else:
            if key in self.busy:
                # a formula that reaches itself (=MAX($A9:A$104)+1 in its own column): Excel keeps the figures the
                # cells had - so does this, from the file as saved, for every cell caught in the loop
                # only the cells in the loop itself - not every cell waiting on it (19/12/2026: the 913 bill's total
                # took the figure saved in the uploaded Excel because it happened to be waiting on a numbering loop)
                self.circ |= set(self.stack[self.stack.index(key):]) if key in self.stack else {key}
                x = self.by_name[sheet]["cells"].get(f"{r},{c}", {}).get("x")
                return float(x) if isinstance(x, (int, float)) else 0.0
            self.busy.add(key)
            self.stack.append(key)
            try:
                tk = (sheet, raw[1])
                tree = self.trees.get(tk)
                if tree is None:
                    try:
                        tree = parse_formula(raw[1], sheet)
                    except BillError:
                        tree = ("e", NAME)
                    self.trees[tk] = tree
                v = self.ev(tree)
                if isinstance(v, list):
                    v = v[0] if v else None
                if v is None:
                    v = 0.0
                if key in self.circ:
                    x = self.by_name[sheet]["cells"].get(f"{r},{c}", {}).get("x")
                    if x is not None:
                        v = float(x) if isinstance(x, (int, float)) else x
                if self.model.get("precision_shown") and isinstance(v, (int, float)) and not isinstance(v, bool):
                    v = self.shown(sheet, r, c, v)
            finally:
                self.busy.discard(key)
                self.stack.pop()
        self.memo[key] = v
        return v

    def shown(self, sheet, r, c, v):
        """Precision as displayed: the figure rounded to the decimals its cell shows (0.00 -> 2, 0.00% -> 4)."""
        cell = self.by_name[sheet]["cells"].get(f"{r},{c}") or {}
        st = self.model["styles"][cell.get("s", 0)] if cell.get("s", 0) < len(self.model["styles"]) else {}
        n = _nf_decimals(st.get("nf") or "General")
        return v if n is None else _round(v, n, ROUND_HALF_UP)

    def rng(self, node):
        _, sh, r1, c1, r2, c2, _isr = node
        sh2 = self.sheet(sh)
        if sh2 is None:
            return [REF]
        r1, c1, r2, c2 = self._clip(sh2, r1, c1, r2, c2)
        return [self.value(sh2, r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]

    def _clip(self, sh2, r1, c1, r2, c2):
        """A range cut to the cells that can hold anything - the used area, and rows / columns typed on this bill
        below or beside it (a whole-column SUM(D:D) is not a million cells)."""
        s = self.by_name[sh2]
        mr, mc = s["maxr"], s["maxc"]
        for k in (self.inputs.get(sh2) or {}):
            if not k.startswith("_"):
                rr, cc = (int(x) for x in k.split(","))
                mr, mc = max(mr, rr), max(mc, cc)
        return r1, c1, min(r2, max(mr, r1)), min(c2, max(mc, c1))

    def grid(self, node):
        """A range as rows of values (VLOOKUP / INDEX / MATCH / SUMPRODUCT), with each cell's address."""
        if node[0] != "ref":
            v = self.ev(node)
            return [[v]] if not isinstance(v, list) else [[x] for x in v], None
        _, sh, r1, c1, r2, c2, _isr = node
        sh2 = self.sheet(sh)
        if sh2 is None:
            return [[REF]], None
        r1, c1, r2, c2 = self._clip(sh2, r1, c1, r2, c2)
        return [[self.value(sh2, r, c) for c in range(c1, c2 + 1)] for r in range(r1, r2 + 1)], (sh2, r1, c1)

    def ev(self, n):
        k = n[0]
        if k == "n" or k == "s" or k == "b":
            return n[1]
        if k == "e":
            return n[1]
        if k == "none":
            return None
        if k == "ref":
            if n[6]:
                return self.rng(n)
            v = self.value(n[1], n[2], n[3])
            return v
        if k == "neg":
            x = _num(self.scalar(self.ev(n[1])))
            return x if isinstance(x, Err) else -x
        if k == "pct":
            x = _num(self.scalar(self.ev(n[1])))
            return x if isinstance(x, Err) else x / 100.0
        if k == "bin":
            return self.binop(n[1], self.scalar(self.ev(n[2])), self.scalar(self.ev(n[3])))
        if k == "fn":
            return self.fn(n[1], n[2])
        return NAME

    @staticmethod
    def scalar(v):
        if isinstance(v, list):
            return v[0] if v else None
        return v

    def binop(self, op, a, b):
        if op == "&":
            if isinstance(a, Err):
                return a
            if isinstance(b, Err):
                return b
            return general(a) + general(b)
        if op in ("=", "<>", "<", ">", "<=", ">="):
            if isinstance(a, Err):
                return a
            if isinstance(b, Err):
                return b
            x, y = (a if a is not None else (0.0 if not isinstance(b, str) else "")), (b if b is not None else (0.0 if not isinstance(a, str) else ""))
            if isinstance(x, str) and isinstance(y, str):
                x, y = x.lower(), y.lower()
            elif isinstance(x, str) or isinstance(y, str):
                res = {"=": False, "<>": True}.get(op)
                if res is not None:
                    return res
                x, y = (1, 0) if isinstance(x, str) else (0, 1)
            else:
                x, y = float(x), float(y)
            return {"=": x == y, "<>": x != y, "<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}[op]
        x, y = _num(a), _num(b)
        if isinstance(x, Err):
            return x
        if isinstance(y, Err):
            return y
        if op == "+":
            return x + y
        if op == "-":
            return x - y
        if op == "*":
            return x * y
        if op == "/":
            return DIV0 if y == 0 else x / y
        if op == "^":
            try:
                return float(x ** y)
            except Exception:
                return VALUE
        return NAME

    def nums(self, args, strict_text=False):
        """The numbers in the arguments as SUM sees them: ranges skip text/blank/TRUE; typed values count."""
        out = []
        for a in args:
            if a[0] == "none":
                continue
            v = self.ev(a)
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, Err):
                        return x
                    if isinstance(x, (int, float)) and not isinstance(x, bool):
                        out.append(float(x))
            else:
                if isinstance(v, Err):
                    return v
                if a[0] == "ref" and (v is None or v == "" or isinstance(v, (str, bool))):
                    continue                             # a referenced blank / text / TRUE cell: Excel leaves it out
                x = _num(v)
                if isinstance(x, Err):
                    if strict_text:
                        return x
                    continue
                out.append(x)
        return out

    def _arg(self, args, i, default=None):
        if i >= len(args) or args[i][0] == "none":
            return default
        return self.scalar(self.ev(args[i]))

    def _narg(self, args, i, default=0.0):
        v = self._arg(args, i, None)
        if v is None:
            return default
        return _num(v)

    def _date(self, v):
        """A date serial (or a date typed as text) -> datetime.date, or an Err."""
        if isinstance(v, Err):
            return v
        if isinstance(v, str):
            for f in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y", "%d %B %Y"):
                try:
                    return _dt.datetime.strptime(v.strip(), f).date()
                except ValueError:
                    pass
            return VALUE
        x = _num(v)
        if isinstance(x, Err):
            return x
        return (EPOCH + _dt.timedelta(days=int(math.floor(x)))).date()

    @staticmethod
    def _serial(d):
        return float((_dt.datetime(d.year, d.month, d.day) - EPOCH).days)

    def fn_more(self, name, args):
        """Functions a consultant's bill may use beyond the everyday ones (5 Nov 2026) - each as Excel works it.
        Returns NotImplemented for a name this does not know."""
        A, N = self._arg, self._narg
        if name in ("TRUE", "FALSE") and not args or name in ("TRUE", "FALSE") and all(a[0] == "none" for a in args):
            return name == "TRUE"
        if name in ("TRUNC", "MROUND", "CEILING", "FLOOR", "CEILING.MATH", "FLOOR.MATH", "MOD", "POWER", "SQRT", "SIGN", "EVEN", "ODD"):
            x = N(args, 0)
            if isinstance(x, Err):
                return x
            if name == "TRUNC":
                nd = N(args, 1, 0.0)
                return _round(x, nd, ROUND_DOWN)
            if name == "MROUND":
                m = N(args, 1)
                if isinstance(m, Err):
                    return m
                if m == 0:
                    return 0.0
                if x * m < 0:
                    return NUM_
                q = _round(_x15(x / m), 0, ROUND_HALF_UP)
                return float(Decimal(repr(q)) * Decimal(repr(m)))
            if name in ("CEILING", "FLOOR", "CEILING.MATH", "FLOOR.MATH"):
                m = N(args, 1, 1.0 if x >= 0 or name.endswith("MATH") else -1.0)
                if isinstance(m, Err):
                    return m
                if m == 0:
                    return 0.0
                if x > 0 and m < 0 and not name.endswith("MATH"):
                    return NUM_
                m = abs(m) if name.endswith("MATH") else m
                q = Decimal(repr(_x15(x))) / Decimal(repr(m))
                q = q.to_integral_value(rounding=(ROUND_CEILING if name.startswith("CEILING") else ROUND_FLOOR)) if x >= 0 or name.endswith("MATH") \
                    else q.to_integral_value(rounding=(ROUND_UP if name.startswith("CEILING") else ROUND_DOWN))
                return float(q * Decimal(repr(m)))
            if name == "MOD":
                d = N(args, 1)
                if isinstance(d, Err):
                    return d
                return DIV0 if d == 0 else float(x - d * math.floor(x / d))
            if name == "POWER":
                y = N(args, 1)
                if isinstance(y, Err):
                    return y
                try:
                    return float(x ** y)
                except Exception:
                    return NUM_
            if name == "SQRT":
                return NUM_ if x < 0 else math.sqrt(x)
            if name == "SIGN":
                return float((x > 0) - (x < 0))
            if name in ("EVEN", "ODD"):
                v = math.ceil(abs(x))
                if name == "EVEN":
                    v += v % 2
                else:
                    v += 1 - v % 2 if v else 1
                return float(v if x >= 0 else -v)
        if name in ("LARGE", "SMALL"):
            xs = self.nums(args[:1])
            if isinstance(xs, Err):
                return xs
            k = N(args, 1)
            if isinstance(k, Err):
                return k
            k = int(k)
            if k < 1 or k > len(xs):
                return NUM_
            return sorted(xs, reverse=(name == "LARGE"))[k - 1]
        if name == "COUNTBLANK":
            n = 0
            for a in args:
                v = self.ev(a)
                for x in (v if isinstance(v, list) else [v]):
                    n += x in (None, "")
            return float(n)
        if name == "NOT":
            v = A(args, 0)
            return v if isinstance(v, Err) else (not bool(_num(v)))
        if name == "CHOOSE":
            k = N(args, 0)
            if isinstance(k, Err):
                return k
            k = int(k)
            return VALUE if k < 1 or k >= len(args) else self.scalar(self.ev(args[k]))
        if name in ("ISNUMBER", "ISTEXT", "ISBLANK", "ISERROR", "ISERR", "ISNA", "ISLOGICAL", "ISNONTEXT"):
            v = A(args, 0)
            if name == "ISNUMBER":
                return isinstance(v, (int, float)) and not isinstance(v, bool)
            if name == "ISTEXT":
                return isinstance(v, str) and v != "" or (isinstance(v, str) and args[0][0] != "ref")
            if name == "ISNONTEXT":
                return not isinstance(v, str) or v == ""
            if name == "ISBLANK":
                return args[0][0] == "ref" and v in (None, "")
            if name == "ISLOGICAL":
                return isinstance(v, bool)
            if name == "ISNA":
                return v is NA
            if name == "ISERR":
                return isinstance(v, Err) and v is not NA
            return isinstance(v, Err)
        if name in ("LOWER", "PROPER", "TRIM", "LEN", "LEFT", "RIGHT", "MID", "VALUE", "N", "T", "REPT", "SUBSTITUTE", "FIND", "SEARCH", "EXACT"):
            v = A(args, 0)
            if isinstance(v, Err):
                return v
            t = general(v) if v is not None else ""
            if name == "LOWER":
                return t.lower()
            if name == "PROPER":
                return re.sub(r"[A-Za-z]+", lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), t)
            if name == "TRIM":
                return re.sub(r" +", " ", t).strip(" ")
            if name == "LEN":
                return float(len(t))
            if name in ("LEFT", "RIGHT"):
                n = N(args, 1, 1.0)
                if isinstance(n, Err):
                    return n
                n = int(n)
                return t[:n] if name == "LEFT" else (t[-n:] if n else "")
            if name == "MID":
                st, n = N(args, 1), N(args, 2)
                if isinstance(st, Err) or isinstance(n, Err):
                    return VALUE
                st, n = int(st), int(n)
                return VALUE if st < 1 or n < 0 else t[st - 1:st - 1 + n]
            if name == "VALUE":
                x = _num(t.replace("AED", "").strip()) if t.strip() else VALUE
                return x
            if name == "N":
                return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else (1.0 if v is True else 0.0)
            if name == "T":
                return v if isinstance(v, str) else ""
            if name == "REPT":
                n = N(args, 1)
                return VALUE if isinstance(n, Err) else t * int(n)
            if name == "SUBSTITUTE":
                old_, new_ = general(A(args, 1, "")), general(A(args, 2, ""))
                inst = A(args, 3)
                if inst is None:
                    return t.replace(old_, new_)
                k, i, out = int(_num(inst)), 0, t
                pos = -1
                for _ in range(k):
                    pos = t.find(old_, pos + 1)
                    if pos < 0:
                        return t
                return t[:pos] + new_ + t[pos + len(old_):]
            if name in ("FIND", "SEARCH"):
                hay = general(A(args, 1, ""))
                st = int(_num(A(args, 2, 1.0)))
                i = (hay.find(t, st - 1) if name == "FIND" else hay.lower().find(t.lower(), st - 1))
                return VALUE if i < 0 else float(i + 1)
            if name == "EXACT":
                return t == general(A(args, 1, ""))
        if name in ("ROWS", "COLUMNS"):
            node = args[0]
            if node[0] == "ref":
                _, _sh, r1, c1, r2, c2, _isr = node
                return float((r2 - r1 + 1) if name == "ROWS" else (c2 - c1 + 1))
            return 1.0
        if name == "HLOOKUP":
            key = A(args, 0)
            g = self.grid(args[1])[0]
            row = int(_num(A(args, 2)))
            approx = bool(_num(A(args, 3, True))) if len(args) > 3 else True
            if not g or row < 1 or row > len(g):
                return REF
            idx = _lookup(list(g[0]), key, 1 if approx else 0)
            return NA if idx is None else g[row - 1][idx]
        if name == "IFS":
            for i in range(0, len(args) - 1, 2):
                c = A(args, i)
                if isinstance(c, Err):
                    return c
                if bool(_num(c)) if not isinstance(c, str) else c != "":
                    return A(args, i + 1)
            return NA
        if name == "SWITCH":
            v = A(args, 0)
            rest = args[1:]
            for i in range(0, len(rest) - 1, 2):
                if self.binop("=", v, self.scalar(self.ev(rest[i]))) is True:
                    return self.scalar(self.ev(rest[i + 1]))
            return self.scalar(self.ev(rest[-1])) if len(rest) % 2 == 1 else NA
        if name in ("MAXIFS", "MINIFS", "AVERAGEIFS"):
            src = [x for row in self.grid(args[0])[0] for x in row]
            pairs = [([x for row in self.grid(args[i])[0] for x in row], self.scalar(self.ev(args[i + 1]))) for i in range(1, len(args) - 1, 2)]
            vals = [float(src[i]) for i in range(len(src)) if all(i < len(pr[0]) and _crit_ok(pr[0][i], pr[1]) for pr in pairs)
                    and isinstance(src[i], (int, float)) and not isinstance(src[i], bool)]
            if name == "AVERAGEIFS":
                return sum(vals) / len(vals) if vals else DIV0
            return float((max if name == "MAXIFS" else min)(vals)) if vals else 0.0
        if name in ("YEAR", "MONTH", "DAY", "WEEKDAY", "EOMONTH", "EDATE", "DAYS", "NETWORKDAYS", "DATEDIF", "TODAY", "NOW", "DATEVALUE", "WORKDAY"):
            if name in ("TODAY", "NOW"):
                return self._serial(_dt.date.today())
            d = self._date(A(args, 0))
            if isinstance(d, Err):
                return d
            if name == "DATEVALUE":
                return self._serial(d)
            if name == "YEAR":
                return float(d.year)
            if name == "MONTH":
                return float(d.month)
            if name == "DAY":
                return float(d.day)
            if name == "WEEKDAY":
                t_ = int(_num(A(args, 1, 1.0)))
                w = d.isoweekday() % 7 + 1                 # Sunday 1 ... Saturday 7
                return float(w if t_ == 1 else (d.isoweekday() if t_ == 2 else d.weekday()))
            if name in ("EOMONTH", "EDATE"):
                m = N(args, 1)
                if isinstance(m, Err):
                    return m
                y, mo = d.year, d.month + int(m)
                y += (mo - 1) // 12
                mo = (mo - 1) % 12 + 1
                import calendar
                last = calendar.monthrange(y, mo)[1]
                return self._serial(_dt.date(y, mo, last if name == "EOMONTH" else min(d.day, last)))
            e = self._date(A(args, 1)) if name not in ("WORKDAY",) else None
            if name == "DAYS":
                return float((d - e).days) if not isinstance(e, Err) else e
            if isinstance(e, Err):
                return e
            if name == "NETWORKDAYS":
                hol = set()
                if len(args) > 2:
                    for x in (self.ev(args[2]) if isinstance(self.ev(args[2]), list) else [self.ev(args[2])]):
                        dd = self._date(x)
                        if not isinstance(dd, Err):
                            hol.add(dd)
                a_, b_, sg = (d, e, 1) if d <= e else (e, d, -1)
                n = 0
                cur = a_
                while cur <= b_:
                    if cur.weekday() < 5 and cur not in hol:
                        n += 1
                    cur += _dt.timedelta(days=1)
                return float(n * sg)
            if name == "DATEDIF":
                unit = general(A(args, 2, "D")).upper()
                if e < d:
                    return NUM_
                if unit == "D":
                    return float((e - d).days)
                months = (e.year - d.year) * 12 + e.month - d.month - (1 if e.day < d.day else 0)
                return float(months if unit == "M" else months // 12)
            if name == "WORKDAY":
                n = int(_num(A(args, 1)))
                cur, step = d, (1 if n >= 0 else -1)
                while n:
                    cur += _dt.timedelta(days=step)
                    if cur.weekday() < 5:
                        n -= step
                return self._serial(cur)
        if name == "TEXTJOIN":
            sep = general(A(args, 0, ""))
            skip = bool(_num(A(args, 1, True)))
            out = []
            for a in args[2:]:
                v = self.ev(a)
                for x in (v if isinstance(v, list) else [v]):
                    if isinstance(x, Err):
                        return x
                    if skip and x in (None, ""):
                        continue
                    out.append(general(x) if x is not None else "")
            return sep.join(out)
        return NotImplemented

    def fn(self, name, args):
        name = name.upper().replace("_XLFN.", "").replace("_XLWS.", "")
        more = self.fn_more(name, args)
        if more is not NotImplemented:
            return more
        if name == "SUM":
            xs = self.nums(args)
            return xs if isinstance(xs, Err) else float(sum(xs))
        if name in ("MAX", "MIN"):
            xs = self.nums(args)
            if isinstance(xs, Err):
                return xs
            return float((max if name == "MAX" else min)(xs)) if xs else 0.0
        if name == "PRODUCT":
            xs = self.nums(args)
            if isinstance(xs, Err):
                return xs
            p = 1.0
            for x in xs:
                p *= x
            return p if xs else 0.0
        if name == "AVERAGE":
            xs = self.nums(args)
            if isinstance(xs, Err):
                return xs
            return sum(xs) / len(xs) if xs else DIV0
        if name in ("COUNT", "COUNTA"):
            n = 0
            for a in args:
                v = self.ev(a)
                for x in (v if isinstance(v, list) else [v]):
                    if name == "COUNT" and isinstance(x, (int, float)) and not isinstance(x, bool):
                        n += 1
                    elif name == "COUNTA" and x not in (None, ""):
                        n += 1
            return float(n)
        if name in ("ROUND", "ROUNDUP", "ROUNDDOWN"):
            x = _num(self.scalar(self.ev(args[0])))
            nd = _num(self.scalar(self.ev(args[1]))) if len(args) > 1 and args[1][0] != "none" else 0.0
            return _round(x, nd, {"ROUND": ROUND_HALF_UP, "ROUNDUP": ROUND_UP, "ROUNDDOWN": ROUND_DOWN}[name])
        if name == "INT":
            x = _num(self.scalar(self.ev(args[0])))
            return x if isinstance(x, Err) else float(math.floor(_x15(x)))
        if name == "ABS":
            x = _num(self.scalar(self.ev(args[0])))
            return x if isinstance(x, Err) else abs(x)
        if name == "IFERROR":
            v = self.scalar(self.ev(args[0]))
            if isinstance(v, Err):
                return self.scalar(self.ev(args[1])) if len(args) > 1 else 0.0
            return v
        if name == "IF":
            c = self.scalar(self.ev(args[0]))
            if isinstance(c, Err):
                return c
            cond = bool(_num(c)) if not isinstance(c, str) else c != ""
            if cond:
                return self.scalar(self.ev(args[1])) if len(args) > 1 else True
            return self.scalar(self.ev(args[2])) if len(args) > 2 and args[2][0] != "none" else False
        if name in ("CONCAT", "CONCATENATE"):
            out = []
            for a in args:
                v = self.ev(a)
                for x in (v if isinstance(v, list) else [v]):
                    if isinstance(x, Err):
                        return x
                    out.append(general(x))
            return "".join(out)
        if name == "AND" or name == "OR":
            vals = [bool(_num(self.scalar(self.ev(a)))) for a in args]
            return all(vals) if name == "AND" else any(vals)
        if name == "UPPER":
            return general(self.scalar(self.ev(args[0]))).upper()
        if name == "TEXT":
            v = self.scalar(self.ev(args[0]))
            if isinstance(v, Err):
                return v
            f = general(self.scalar(self.ev(args[1]))) if len(args) > 1 else ""
            if not f:
                return general(v)
            try:
                import est_bills_render as _BR
                return _BR.fmt(v, f)
            except Exception:
                return general(v)
        if name == "DATE":
            y, m, d = (_num(self.scalar(self.ev(a))) for a in args[:3])
            for x in (y, m, d):
                if isinstance(x, Err):
                    return x
            y, m, d = int(y), int(m), int(d)
            y += (m - 1) // 12; m = (m - 1) % 12 + 1
            base = _dt.date(1899, 12, 30)
            return float((_dt.date(y, m, 1) - base).days + d - 1)
        if name == "SUBTOTAL":
            code = int(_num(self.scalar(self.ev(args[0]))) or 9)
            skip_hidden = code > 100
            code %= 100
            xs, n_all = [], 0
            for a in args[1:]:
                for v, addr in self._cells_for_subtotal(a, skip_hidden):
                    if isinstance(v, Err):
                        return v
                    if v not in (None, ""):
                        n_all += 1
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        xs.append(float(v))
            if code == 9:
                return float(sum(xs))
            if code == 1:
                return sum(xs) / len(xs) if xs else DIV0
            if code == 2:
                return float(len(xs))
            if code == 3:
                return float(n_all)
            if code in (4, 5):
                return float((max if code == 4 else min)(xs)) if xs else 0.0
            if code == 6:
                p_ = 1.0
                for x in xs:
                    p_ *= x
                return p_ if xs else 0.0
            return NAME
        if name in ("SUMIF", "COUNTIF", "AVERAGEIF"):
            rng_ = self.grid(args[0])[0]
            crit = self.scalar(self.ev(args[1]))
            src = self.grid(args[2])[0] if name != "COUNTIF" and len(args) > 2 and args[2][0] != "none" else rng_
            flat_r = [x for row in rng_ for x in row]
            flat_s = [x for row in src for x in row]
            hits = [i for i, x in enumerate(flat_r) if _crit_ok(x, crit)]
            if name == "COUNTIF":
                return float(len(hits))
            vals = [float(flat_s[i]) for i in hits if i < len(flat_s) and isinstance(flat_s[i], (int, float)) and not isinstance(flat_s[i], bool)]
            if name == "SUMIF":
                return float(sum(vals))
            return sum(vals) / len(vals) if vals else DIV0
        if name in ("SUMIFS", "COUNTIFS"):
            off = 1 if name == "SUMIFS" else 0
            src = [x for row in self.grid(args[0])[0] for x in row] if name == "SUMIFS" else None
            pairs = []
            for i in range(off, len(args) - 1, 2):
                pairs.append(([x for row in self.grid(args[i])[0] for x in row], self.scalar(self.ev(args[i + 1]))))
            n_ = max((len(pr[0]) for pr in pairs), default=0)
            ok = [all(i < len(pr[0]) and _crit_ok(pr[0][i], pr[1]) for pr in pairs) for i in range(n_)]
            if name == "COUNTIFS":
                return float(sum(ok))
            return float(sum(float(src[i]) for i in range(min(n_, len(src))) if ok[i] and isinstance(src[i], (int, float)) and not isinstance(src[i], bool)))
        if name == "SUMPRODUCT":
            arrs = [[x for row in self.grid(a)[0] for x in row] for a in args]
            if not arrs:
                return 0.0
            n_ = len(arrs[0])
            if any(len(a) != n_ for a in arrs):
                return VALUE
            tot = 0.0
            for i in range(n_):
                p_ = 1.0
                for a in arrs:
                    x = a[i]
                    if isinstance(x, Err):
                        return x
                    p_ *= float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else 0.0
                tot += p_
            return tot
        if name == "VLOOKUP":
            key = self.scalar(self.ev(args[0]))
            rows_ = self.grid(args[1])[0]
            col = int(_num(self.scalar(self.ev(args[2]))))
            approx = True
            if len(args) > 3 and args[3][0] != "none":
                approx = bool(_num(self.scalar(self.ev(args[3]))))
            if col < 1 or (rows_ and col > len(rows_[0])):
                return REF
            idx = _lookup([r[0] for r in rows_], key, 1 if approx else 0)
            return NA if idx is None else rows_[idx][col - 1]
        if name == "MATCH":
            key = self.scalar(self.ev(args[0]))
            g = self.grid(args[1])[0]
            flat = [x for row in g for x in row]
            mt = int(_num(self.scalar(self.ev(args[2])))) if len(args) > 2 and args[2][0] != "none" else 1
            idx = _lookup(flat, key, mt)
            return NA if idx is None else float(idx + 1)
        if name == "INDEX":
            g = self.grid(args[0])[0]
            r_ = int(_num(self.scalar(self.ev(args[1])))) if len(args) > 1 and args[1][0] != "none" else 0
            c_ = int(_num(self.scalar(self.ev(args[2])))) if len(args) > 2 and args[2][0] != "none" else 0
            if len(g) == 1 and not c_:
                r_, c_ = 1, r_
            if not c_:
                c_ = 1
            if r_ < 1 or r_ > len(g) or c_ < 1 or c_ > len(g[0]):
                return REF
            return g[r_ - 1][c_ - 1]
        return NAME

    def _cells_for_subtotal(self, node, skip_hidden):
        """The cells SUBTOTAL adds: a range's cells less the ones that are SUBTOTALs themselves (Excel leaves nested
        subtotals out), and for 101-111 less hidden rows."""
        if node[0] != "ref":
            v = self.ev(node)
            return [(x, None) for x in (v if isinstance(v, list) else [v])]
        _, sh, r1, c1, r2, c2, _isr = node
        sh2 = self.sheet(sh)
        if sh2 is None:
            return [(REF, None)]
        r1, c1, r2, c2 = self._clip(sh2, r1, c1, r2, c2)
        s = self.by_name[sh2]
        hid = set(s.get("hidden_rows") or []) if skip_hidden else set()
        out = []
        for r in range(r1, r2 + 1):
            if r in hid:
                continue
            for c in range(c1, c2 + 1):
                raw = self.raw(sh2, r, c)
                if raw and raw[0] == "f" and re.match(r"\s*SUBTOTAL\s*\(", raw[1], re.I):
                    continue
                out.append((self.value(sh2, r, c), (r, c)))
        return out

    def all_values(self, only_visible=False):
        """Every cell's figure: {sheet: {"r,c": value}} (formulas worked out, typed cells as typed)."""
        out = {}
        for s in self.model["sheets"]:
            if only_visible and not s["visible"]:
                continue
            vals = {}
            keys = set(s["cells"]) | {k for k in self.inputs.get(s["name"], {}) if not k.startswith("_")}
            for k in sorted(keys, key=lambda k: tuple(int(x) for x in k.split(","))):   # same order every run
                r, c = (int(x) for x in k.split(","))
                v = self.value(s["name"], r, c)
                if v is not None:
                    vals[k] = v
            out[s["name"]] = vals
        return out


def calculate(model, inputs=None):
    return Book(model, inputs).all_values()


def check_against_excel(model):
    """How many formulas give Excel's own figure (the file as saved) - the engine checking itself on a new format."""
    b = Book(model)
    total = same = mismatch = 0
    bad = []
    for s in model["sheets"]:
        for k, cell in s["cells"].items():
            if "f" not in cell or "x" not in cell:
                continue
            x = cell["x"]
            r, c = (int(v) for v in k.split(","))
            v = b.value(s["name"], r, c)
            total += 1
            if _same(v, x):
                same += 1
                continue
            if x is not None:
                mismatch += 1                    # Excel saved a figure and this one is not it (no saved figure: nothing to compare)
            if len(bad) < 30 and x is not None:
                bad.append({"sheet": s["name"], "cell": f"{get_column_letter(c)}{r}", "formula": "=" + cell["f"], "excel": x, "here": repr(v)})
    return {"formulas": total, "same": same, "different": bad, "mismatch": mismatch}


def _same(v, x):
    if x is None:
        return v in (None, 0, 0.0, "")
    if isinstance(x, str) and x.startswith("#"):
        return isinstance(v, Err)
    if isinstance(x, bool) or isinstance(v, bool):
        return bool(x) == bool(v)
    if isinstance(x, (int, float)):
        if isinstance(v, Err) or isinstance(v, str):
            return False
        v = 0.0 if v is None else float(v)
        return abs(v - float(x)) <= max(1e-6, abs(float(x)) * 1e-9)
    return general(v) == str(x)


# ============================================================================ what is typed each month

PCT_HEAD = re.compile(r"\b(previous|prev\.?)\b", re.I)
TOT_HEAD = re.compile(r"\b(total|cumulative|cumm?\.?|up ?to ?date|to date)\b", re.I)
CUR_HEAD = re.compile(r"\b(current|this (month|period|bill))\b", re.I)


def _text(s, r, c):
    cell = s["cells"].get(f"{r},{c}")
    if not cell:
        return ""
    v = cell.get("v")
    return v if isinstance(v, str) else ""


MAP_VERSION = 7          # 5: the item / unit / last column of each progress table; 6: fees on a hidden sheet the cover uses
                         # 7: the fees' total for the current bill, not "claimed in previous bills" (909 APP C)
MODEL_VERSION = 4          # what read_format keeps: 3 = the sheet's default sizes and its print set-up


def find_inputs(model):
    """Where the month's figures go, per sheet:
       progress tables  - lines with Previous % / Current % / Total % (Total typed, Previous rolled from last month)
       bill no. and issue date on the cover
       previous payments table (one row per bill paid)
       the amount in words under the total due."""
    out = {"progress": [], "bill_no": None, "issue_date": None, "payments": [], "words": [], "total_due": None, "signs": [], "fees": [], "v": MAP_VERSION}
    # hidden sheets a printed sheet takes figures from (the MEP bill's APP B: ='APP B'!D22 on the IPA cover) - their
    # tables are this bill's to fill like any other, the sheet just does not print
    used_hidden = set()
    for s0 in model["sheets"]:
        if not s0.get("visible", True):
            continue
        for cell in s0["cells"].values():
            f = cell.get("f")
            if f and "!" in f:
                for h in model["sheets"]:
                    if not h.get("visible", True) and (("'" + h["name"] + "'!") in f or (h["name"] + "!") in f):
                        used_hidden.add(h["name"])
    for s in model["sheets"]:
        name = s["name"]
        # ---- header row of a progress table: a "Previous" and a "Total/Cumulative" with % under / in it
        for r in range(1, min(s["maxr"], 40) + 1):
            heads = {}
            for c in range(1, s["maxc"] + 1):
                t = " ".join(filter(None, [_text(s, r, c), _text(s, r + 1, c)]))
                if not t:
                    continue
                heads[c] = t
            prev = [c for c, t in heads.items() if PCT_HEAD.search(t)]
            tot = [c for c, t in heads.items() if TOT_HEAD.search(t) and not re.search(r"amount|value|contract", t, re.I)]
            if not prev or not tot:
                continue
            # the % group: the first Previous whose header carries % (or the first Previous)
            pc = next((c for c in prev if "%" in heads[c]), prev[0])
            tc = next((c for c in tot if c > pc and ("%" in heads[c] or c - pc <= 3)), None)
            if not tc:
                continue
            cc = next((c for c in range(pc + 1, tc) if CUR_HEAD.search(heads.get(c, ""))), (pc + 1 if tc - pc == 2 else None))
            amount_c = None
            for c in range(pc - 1, 0, -1):
                t = (heads.get(c) or "").lower()
                if re.search(r"amount|value|total|cost", t):
                    amount_c = c; break
            desc_c = next((c for c, t in heads.items() if re.search(r"description", t, re.I) and c < pc and c != amount_c), None) or \
                     next((c for c, t in heads.items() if re.search(r"work|item", t, re.I) and c < pc and c != amount_c), None)
            unit_c = next((c for c, t in heads.items() if re.fullmatch(r"\s*unit\s*", t, re.I) and c < pc), None)
            # the item / ref. no. column: a heading like Item, Ref, No., S.No left of the description (the last such: BOQ ref over CSI ref)
            item_c = None
            for c in sorted(heads):
                if desc_c and c >= desc_c:
                    break
                if re.search(r"\b(item|ref|no|s\.?\s*no|sr)\b", heads[c], re.I):
                    item_c = c
            item_c = item_c or 1
            start = r + 2 if any(_text(s, r + 1, c) for c in (pc, tc)) else r + 1
            lines = []
            for rr in range(start, s["maxr"] + 1):
                tcell = s["cells"].get(f"{rr},{tc}")
                pcell = s["cells"].get(f"{rr},{pc}")
                ccell = s["cells"].get(f"{rr},{cc}") if cc else None
                typed_t = tcell is not None and "v" in tcell and isinstance(tcell.get("v"), (int, float))
                typed_p = pcell is not None and "v" in pcell and isinstance(pcell.get("v"), (int, float))
                typed_c = ccell is not None and "v" in ccell and isinstance(ccell.get("v"), (int, float))
                if not (typed_t or typed_p):
                    continue
                if tcell is not None and "f" in tcell and pcell is not None and "f" in pcell:
                    continue
                desc = ""
                if desc_c:
                    desc = _text(s, rr, desc_c)
                if not desc:
                    for c in range(1, pc):
                        t = _text(s, rr, c)
                        if len(t) > len(desc) and c != amount_c:
                            desc = t
                # where this month's figure is typed: Total % (most formats) or Current % (Total = Previous + Current)
                how = "tot" if typed_t else ("cur" if typed_c and tcell is not None and "f" in tcell else None)
                follows = ""
                if not how and tcell is not None and "f" in tcell:
                    f = tcell["f"]
                    m2 = re.match(r"^'?([^'!]+)'?!", f)
                    if "!" in f and m2:
                        follows = f"set on the {m2.group(1).strip()} sheet"
                    else:
                        m3 = re.fullmatch(r"\$?([A-Z]{1,3})\$?(\d+)", f.strip())
                        follows = f"follows the line on row {m3.group(2)}" if m3 else "worked out by the sheet"
                item = s["cells"].get(f"{rr},{item_c}", {}).get("v") if s["cells"].get(f"{rr},{item_c}") else None
                lines.append({"r": rr, "item": general(item) if item is not None else "", "desc": desc[:300],
                              "unit": _text(s, rr, unit_c) if unit_c else "",
                              "typed_total": typed_t, "typed_prev": typed_p, "typed_cur": typed_c, "how": how, "follows": follows})
            if lines:
                out["progress"].append({"sheet": name, "head_row": r, "prev_c": pc, "cur_c": cc, "tot_c": tc, "amount_c": amount_c,
                                        "desc_c": desc_c, "item_c": item_c, "unit_c": unit_c, "start": start,
                                        "last_c": max([c for c in heads] + [tc]), "lines": lines})
            break                                   # one progress table per sheet
        # ---- cover: bill no. / issue date (the cell to the right of the label)
        for k, cell in s["cells"].items():
            v = cell.get("v")
            if not isinstance(v, str):
                continue
            r, c = (int(x) for x in k.split(","))
            t = v.strip().lower()
            if out["bill_no"] is None and re.match(r"^(interim\s+)?(bill|payment application|ipa|certificate)\s*(no|number|#)\.?\s*:?\s*$", t):
                vc = _right(s, r, c)
                if vc:
                    out["bill_no"] = {"sheet": name, "r": r, "c": vc}
            if out["issue_date"] is None and re.match(r"^(issue|submission|bill)\s*date\s*:?\s*$|^date\s+of\s+(issue|submission)\s*:?\s*$", t):
                vc = _right(s, r, c)
                if vc:
                    out["issue_date"] = {"sheet": name, "r": r, "c": vc}
            if out["total_due"] is None and re.search(r"total\s+amount\s+(due|payable)", t):
                tcol = None
                for cc in range(c + 1, s["maxc"] + 1):
                    x = s["cells"].get(f"{r},{cc}")
                    if x and ("f" in x or isinstance(x.get("v"), (int, float))):
                        tcol = cc; break
                if tcol:
                    out["total_due"] = {"sheet": name, "r": r, "c": tcol}
                    for rr in range(r + 1, r + 4):
                        for cc in range(1, s["maxc"] + 1):
                            w = _text(s, rr, cc)
                            if re.search(r"dirham|aed|only", w, re.I) and re.search(r"thousand|hundred|million|only", w, re.I):
                                out["words"].append({"sheet": name, "r": rr, "c": cc, "upper": w.upper() == w,
                                                     "of": {"sheet": name, "r": r, "c": tcol}})
                                break
        # ---- previous payments: the table under "Payment Certificate No" with a total row
        for k, cell in s["cells"].items():
            v = cell.get("v")
            if not isinstance(v, str) or not re.search(r"payment\s+certificate\s+no", v, re.I):
                continue
            r, c = (int(x) for x in k.split(","))
            cols = {}
            for cc in range(1, s["maxc"] + 1):
                t = _text(s, r, cc).lower()
                if not t:
                    continue
                if "certificate" in t:
                    cols["desc"] = cc
                elif "submission" in t:
                    cols["submitted"] = cc
                elif "certification" in t:
                    cols["certified"] = cc
                elif "receipt" in t or "received" in t:
                    cols["received"] = cc
                elif "amount" in t:
                    cols["amount"] = cc
            total_r = None
            for pat in (r"total.*(previous|received)", r"^\s*total\b(?!\s+for)"):
                for rr in range(r + 1, s["maxr"] + 1):
                    if any(re.search(pat, _text(s, rr, cc), re.I) for cc in range(1, cols.get("amount", c) + 1)):
                        total_r = rr; break
                if total_r:
                    break
            if cols.get("amount") and total_r:
                out["payments"].append({"sheet": name, "head_row": r, "total_row": total_r, "cols": cols})
            break
        # ---- payments to authorities (and any other small table): a "Description | Invoice reference | Amount" head
        # with a total row under it - its rows are typed line by line
        for k, cell in sorted(s["cells"].items(), key=lambda kv: [int(x) for x in kv[0].split(",")]):
            v = cell.get("v")
            if not isinstance(v, str) or not re.fullmatch(r"\s*(description|particulars)\s*", v, re.I):
                continue
            r, c = (int(x) for x in k.split(","))
            heads = {cc: _text(s, r, cc).lower() for cc in range(1, s["maxc"] + 1) if _text(s, r, cc)}
            ref_c = next((cc for cc, t in heads.items() if cc > c and re.search(r"invoice|reference|receipt|ref\b", t)), None)
            amt_c = next((cc for cc, t in heads.items() if cc > c and re.search(r"amount", t)), None)
            if not (ref_c and amt_c) or (not s.get("visible", True) and name not in used_hidden) \
                    or any(p["sheet"] == name and p["head_row"] == r for p in out["payments"]):
                continue
            tots = [rr for rr in range(r + 1, min(r + 60, s["maxr"]) + 1)
                    if any(re.search(r"\btotal\b", _text(s, rr, cc), re.I) for cc in range(1, amt_c))]
            # the table's total for THIS bill: 909 APP C has "Sub-Total claimed in Previous Bills" (row 10) above the
            # earlier bills' lines and "Sub - Total from Current Bill" (row 29) - the second one (04/12/2026)
            words = lambda rr: " ".join(_text(s, rr, cc) for cc in range(1, amt_c))
            total_r = next((rr for rr in tots if re.search(r"current|this\s+bill", words(rr), re.I)), None) \
                or next((rr for rr in tots if not re.search(r"previous|earlier|claimed\s+in", words(rr), re.I)), None) \
                or (tots[0] if tots else None)
            if not total_r:
                continue
            cols = {"desc": c, "ref": ref_c, "amount": amt_c}
            sn = next((cc for cc, t in heads.items() if cc < c and re.search(r"^(sn|sl|s\.?\s*no|no)\b", t)), None)
            if sn:
                cols["sn"] = sn
            out["fees"].append({"sheet": name, "head_row": r, "total_row": total_r, "cols": cols, "hidden": not s.get("visible", True)})
            break
        if s.get("visible", True):
            out["signs"].extend(find_signs(s))
    return out


def _img_ratio(im):
    try:
        from PIL import Image
        w, h = Image.open(io.BytesIO(base64.b64decode(im["data"]))).size
        return w / max(1, h)
    except Exception:
        return 2.0


STAMP_PT = 68                                  # the company stamp on the printed page: 68 pt (2.4 cm) square


def is_stamp(im):
    """The round company stamp: a square picture in coloured ink (blue / red / purple), not a client's square
    logo in black and grey, not a signature."""
    if im.get("sig"):
        return False
    if "_stamp" not in im:
        ok = False
        try:
            from PIL import Image
            I = Image.open(io.BytesIO(base64.b64decode(im["data"]))).convert("RGBA")
            w, h = I.size
            if 0.9 <= w / max(1, h) <= 1.1:
                bg = Image.new("RGBA", I.size, (255, 255, 255, 255)); bg.alpha_composite(I)
                J = bg.convert("RGB").resize((48, 48))
                px, hs = list(J.getdata()), list(J.convert("HSV").getdata())
                ink = [i for i, q in enumerate(px) if min(q) < 190]
                ok = len(ink) >= 0.1 * len(px) and sum(hs[i][1] for i in ink) / len(ink) / 255 >= 0.25
        except Exception:
            ok = False
        im["_stamp"] = ok
    return im["_stamp"]


def stamp_sheets(model):
    """{sheet name: the stamp picture} for the printed sheets that carry the company stamp - it goes at the
    bottom right of each of their pages instead of wherever it was dropped on the sheet."""
    out = {}
    for s in model["sheets"]:
        if not s.get("visible", True):
            continue
        st = next((im for im in s.get("images", []) if is_stamp(im)), None)
        if st:
            out[s["name"]] = st
    return out


def _stamp_png(im):
    raw = base64.b64decode(im["data"])
    if im.get("ext") == "png":
        return raw
    from PIL import Image
    b = io.BytesIO(); Image.open(io.BytesIO(raw)).save(b, "PNG")
    return b.getvalue()


def _hf_stamp(xml):
    """The sheet's footer gets the stamp picture on the right (&G), on every page as Excel prints it."""
    def add(t):
        t = t.replace("&amp;G", "")
        if "&amp;R" in t:
            return t.replace("&amp;R", "&amp;R&amp;G", 1)
        return t + "&amp;R&amp;G"
    m = re.search(r"<headerFooter\b([^>]*)(/>|>(.*?)</headerFooter>)", xml, re.S)
    if not m:
        body = "<oddFooter>&amp;R&amp;G</oddFooter>"
        new = f"<headerFooter>{body}</headerFooter>"
        for tag in ("pageSetup", "pageMargins", "printOptions"):
            mm = re.search(rf"<{tag}\b[^>]*?(/>|>.*?</{tag}>)", xml, re.S)
            if mm:
                return xml[:mm.end()] + new + xml[mm.end():]
        return xml.replace("</sheetData>", "</sheetData>" + new, 1)
    inner = m.group(3) or ""
    if "<oddFooter" in inner:
        inner = re.sub(r"<oddFooter>(.*?)</oddFooter>", lambda x: f"<oddFooter>{add(x.group(1))}</oddFooter>", inner, flags=re.S)
        inner = re.sub(r"<oddFooter/>", "<oddFooter>&amp;R&amp;G</oddFooter>", inner)
    else:
        # oddFooter comes after oddHeader
        if "</oddHeader>" in inner:
            inner = inner.replace("</oddHeader>", "</oddHeader><oddFooter>&amp;R&amp;G</oddFooter>", 1)
        else:
            inner = "<oddFooter>&amp;R&amp;G</oddFooter>" + inner
    for tag in ("evenFooter", "firstFooter"):
        inner = re.sub(rf"<{tag}>(.*?)</{tag}>", lambda x, tag=tag: f"<{tag}>{add(x.group(1))}</{tag}>", inner, flags=re.S)
    return xml[:m.start()] + f"<headerFooter{m.group(1)}>{inner}</headerFooter>" + xml[m.end():]


def _legacy_hf(xml, rid):
    """<legacyDrawingHF> goes after drawing / legacyDrawing and before picture, oleObjects, controls, tableParts..."""
    xml = re.sub(r"<legacyDrawingHF\b[^>]*/>", "", xml)
    tag = f'<legacyDrawingHF xmlns:r="{R_NS}" r:id="{rid}"/>'
    for t in ("picture", "oleObjects", "controls", "webPublishItems", "tableParts", "extLst"):
        mm = re.search(rf"<{t}\b", xml)
        if mm:
            return xml[:mm.start()] + tag + xml[mm.start():]
    return xml.replace("</worksheet>", tag + "</worksheet>")


def _stamp_vml(n, w=None, h=None):
    w, h = w or STAMP_PT, h or STAMP_PT
    return (f'<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:x="urn:schemas-microsoft-com:office:excel">'
            f'<o:shapelayout v:ext="edit"><o:idmap v:ext="edit" data="{900 + n}"/></o:shapelayout>'
            '<v:shapetype id="_x0000_t75" coordsize="21600,21600" o:spt="75" o:preferrelative="t" path="m@4@5l@4@11@9@11@9@5xe" filled="f" stroked="f">'
            '<v:stroke joinstyle="miter"/><v:formulas><v:f eqn="if lineDrawn pixelLineWidth 0"/><v:f eqn="sum @0 1 0"/><v:f eqn="sum 0 0 @1"/>'
            '<v:f eqn="prod @2 1 2"/><v:f eqn="prod @3 21600 pixelWidth"/><v:f eqn="prod @3 21600 pixelHeight"/><v:f eqn="sum @0 0 1"/>'
            '<v:f eqn="prod @6 1 2"/><v:f eqn="prod @7 21600 pixelWidth"/><v:f eqn="sum @8 21600 0"/><v:f eqn="prod @7 21600 pixelHeight"/>'
            '<v:f eqn="sum @10 21600 0"/></v:formulas><v:path o:extrusionok="f" gradientshapeok="t" o:connecttype="rect"/><o:lock v:ext="edit" aspectratio="t"/></v:shapetype>'
            f'<v:shape id="RF" o:spid="_x0000_s{(900 + n) * 1024 + 1}" type="#_x0000_t75" style="position:absolute;margin-left:0;margin-top:0;width:{w:.1f}pt;height:{h:.1f}pt;z-index:1">'
            '<v:imagedata o:relid="rId1" o:title="Stamp"/><o:lock v:ext="edit" rotation="t"/></v:shape></xml>')


SIGN_LABEL = re.compile(r"^\s*((prepared|checked|approved|verified|submitted|reviewed|certified)\s+by|signature)\s*:?\s*$", re.I)


def find_signs(s):
    """The signing places on a sheet: a "Prepared by:" / "Checked by:" / "Signature :" label, the name under it
    ("Name: Anoop S"), the designation under that, and the signature picture beside it (if the format has one)."""
    out = []
    txt = lambda r, c: _text(s, r, c)
    for k, cell in s["cells"].items():
        v = cell.get("v")
        if not isinstance(v, str) or not SIGN_LABEL.match(v):
            continue
        r, c = (int(x) for x in k.split(","))
        name = None
        for rr in range(r, r + 5):
            for cc in (c, c + 1):
                t = txt(rr, cc)
                if not t or (rr == r and cc == c):
                    continue
                m = re.match(r"^\s*name\s*:?\s*(.*)$", t, re.I)
                if m:
                    if m.group(1).strip():
                        name = {"r": rr, "c": cc, "prefix": t[:len(t) - len(m.group(1))], "orig": m.group(1).strip()}
                    else:                                   # "Name:" with the name in the next cell
                        nc = next((x for x in range(cc + 1, cc + 4) if txt(rr, x)), None)
                        if nc:
                            name = {"r": rr, "c": nc, "prefix": "", "orig": txt(rr, nc)}
                    break
            if name:
                break
        if not name:                                        # no "Name:" - the first words under the label
            for rr in range(r + 1, r + 4):
                t = txt(rr, c)
                if t and not SIGN_LABEL.match(t):
                    name = {"r": rr, "c": c, "prefix": "", "orig": t}
                    break
        if not name:
            continue
        title = None
        for rr in range(name["r"] + 1, name["r"] + 3):
            t = txt(rr, name["c"]) or txt(rr, c)
            if t and not SIGN_LABEL.match(t) and not re.match(r"^\s*(name|date)\b", t, re.I):
                title = {"r": rr, "c": name["c"] if txt(rr, name["c"]) else c, "orig": t}
                break
        # the signature picture anchored around the label - not the round company stamp (square), not a logo
        cands = []
        for i, im in enumerate(s.get("images", [])):
            ir, ic = im["r"] + 1, im["c"] + 1
            if not (r - 3 <= ir <= name["r"] and c - 1 <= ic <= c + 2) or ir <= 8:
                continue
            ratio = _img_ratio(im)
            if 0.82 <= ratio <= 1.22:
                continue                                    # square: the company stamp
            cands.append((abs(ir - r) + 2 * abs(ic - c), i))
        out.append({"sheet": s["name"], "label": v.strip().rstrip(":").strip(), "r": r, "c": c, "name": name, "title": title, "img": None, "_c": cands})
    # each picture belongs to one signing place: the nearest
    pairs = sorted((d, bi, i) for bi, b in enumerate(out) for d, i in b["_c"])
    used_b, used_i = set(), set()
    for d, bi, i in pairs:
        if bi in used_b or i in used_i:
            continue
        out[bi]["img"] = i; used_b.add(bi); used_i.add(i)
    for b in out:
        b.pop("_c", None)
    out.sort(key=lambda x: (x["r"], x["c"]))
    return out


def _right(s, r, c):
    for cc in range(c + 1, min(c + 6, s["maxc"] + 1)):
        x = s["cells"].get(f"{r},{cc}")
        if x and ("v" in x or "f" in x):
            return cc
        merged = next((m for m in s["merges"] if m[0] <= r <= m[2] and m[1] <= c <= m[3]), None)
        if merged and cc <= merged[3]:
            continue
    # the next cell, empty in the format
    return c + 1


# ============================================================================ the month's bill

REV_RE = re.compile(r"\s*[-/ (]?\s*\b(R|Rev\.?|Revision)\s*\.?\s*\d+\s*\)?\s*$", re.I)


def strip_rev(t):
    """A bill no. without its revision: '7-R2', 'IPA 07 Rev 2', 'IPA-07 (R2)', 'IPA-7 Rev.1', 'PC-03 R 2' -> the bill."""
    return REV_RE.sub("", str(t or "").strip())


def bill_num_match(t):
    """The bill's own number in a label: the last number that is not a year ('IPA 07/2026' -> 07)."""
    ms = list(re.finditer(r"\d+", t or ""))
    real = [m for m in ms if not (len(m.group(0)) == 4 and 1990 <= int(m.group(0)) <= 2100)]
    return (real or ms or [None])[-1]


def bill_no_next(v):
    """'9' -> 10, '7-R2' -> 8, 'IPA 08' -> 'IPA 09', 'IPA 07 Rev 2' -> 'IPA 08', 'IPA 07/2026' -> 'IPA 08/2026', 8.0 -> 9."""
    if isinstance(v, (int, float)):
        return float(int(v) + 1)
    s = strip_rev(v)                                             # a revision suffix goes
    m = bill_num_match(s)
    if not m:
        if re.search(r"\bpre[\s-]*final\b", s, re.I):
            return re.sub(r"\bpre[\s-]*final\b", "Final", s, flags=re.I)       # after the pre-final bill: the final bill
        return s
    n = m.group(0)
    return s[:m.start()] + str(int(n) + 1).zfill(len(n)) + s[m.end():]


def date_input(model, t):
    """The issue date as the format has it: typed as text (06.10.2026) is written the same way, else a real date."""
    d = model["map"]["issue_date"]
    sd = next(x for x in model["sheets"] if x["name"] == d["sheet"])
    was = (sd["cells"].get(f"{d['r']},{d['c']}") or {}).get("v")
    if isinstance(was, str) and re.match(r"^\s*\d{1,2}([./-])\d{1,2}\1\d{2,4}\s*$", was):
        sep = re.search(r"[./-]", was).group(0)
        return f"{t.day:02d}{sep}{t.month:02d}{sep}{t.year}"
    return _serial(t)


def fees_out(model):
    """A template holds no authority payments (01/12/2026): the lines of every fees table (APP B) taken out of the
    workbook as read - its headings, columns, formulas and total row stay. -> the lines found that were shown (not
    the headings, not the lines hidden in the file), [{sheet, desc, ref, amount}]; the model is changed in place."""
    found = []
    for t in (model.get("map") or {}).get("fees", []):
        s = next((x for x in model["sheets"] if x["name"] == t["sheet"]), None)
        if not s:
            continue
        hid = set(s.get("hidden_rows") or [])
        cols = t["cols"]
        val = lambda r, c: (s["cells"].get(f"{r},{c}") or {}).get("v") if c else None
        for r in range(t["head_row"] + 1, t["total_row"]):
            d, ref, a = val(r, cols.get("desc")), val(r, cols.get("ref")), val(r, cols.get("amount"))
            if fee_total_label(d):
                continue                                 # "Sub-Total claimed in Previous Bills": kept as it is
            if r not in hid and any(x not in (None, "") for x in (d, ref, a)) and not (isinstance(d, str) and FEE_HEAD_RE.match(d) and a in (None, "")):
                found.append({"sheet": t["sheet"], "desc": d, "ref": ref, "amount": a})
            for c in cols.values():
                x = s["cells"].get(f"{r},{c}") if c else None
                if x:
                    x.pop("v", None); x.pop("f", None)
    return found


def bill_no_first(v):
    """The first bill's no., written as the format writes it: 9 -> 1, 'IPA 08' -> 'IPA 01', '7-R2' -> '1'."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return 1.0
    s = strip_rev(general(v)) if v not in (None, "") else ""
    m = bill_num_match(s)
    if not m:
        return 1.0
    n = m.group(0)
    return s[:m.start()] + "1".zfill(len(n)) + s[m.end():]


def first_bill(model, figures, today=None):
    """IPA 1 from a bill format (template), 01/12/2026. The uploaded workbook is a template, never a bill: nothing
    in it counts as previous. Every Previous is 0 (Previous %, previous payments, fees claimed in earlier bills).
    figures=True: the workbook's own figures are THIS bill's - work done to date becomes this month's, its authority
    fees are this bill's lines, and the consultant's formulas give the rest (the total is the workbook's own).
    figures=False: the layout only - nothing done yet, no fees."""
    values = calculate(model, {})
    inputs = {}
    mp = model["map"]
    sheets = {x["name"]: x for x in model["sheets"]}

    def put(sh, r, c, v):
        inputs.setdefault(sh, {})[f"{r},{c}"] = v

    def cellv(sh, r, c):
        k = f"{r},{c}"
        if k in inputs.get(sh, {}):
            return inputs[sh][k]
        x = sheets[sh]["cells"].get(k)
        return None if not x else (x.get("v") if "v" in x else ("=" + x["f"] if "f" in x else None))

    for t in mp["progress"]:
        sh = t["sheet"]
        vals = values.get(sh, {})
        for ln in t["lines"]:
            r = ln["r"]
            tot = vals.get(f"{r},{t['tot_c']}")
            tot = float(tot) if figures and isinstance(tot, (int, float)) else 0.0
            put(sh, r, t["prev_c"], 0.0)                     # typed or a formula: nothing billed before IPA 1
            if ln.get("typed_total"):
                put(sh, r, t["tot_c"], tot)
            elif ln.get("how") == "cur" and t.get("cur_c"):
                put(sh, r, t["cur_c"], tot)                 # Total = Previous (0) + Current
    if mp.get("bill_no"):
        b = mp["bill_no"]
        put(b["sheet"], b["r"], b["c"], bill_no_first(values.get(b["sheet"], {}).get(f"{b['r']},{b['c']}")))
    if mp.get("issue_date"):
        d = mp["issue_date"]
        put(d["sheet"], d["r"], d["c"], date_input(model, today or _dt.date.today()))
    # no previous payments on the first bill: every line emptied (its own Sl No too) - except the advance payment
    # received (advance / mobilisation / down payment), which is not a bill: the consultant's "Less: Advance Recovery"
    # is worked out from it (925: 'APP A'!E5 x the % done) - and the table's own labels ("Previous Payments")
    for p in mp.get("payments", []):
        sh = p["sheet"]
        cols = p["cols"]
        cs = sorted(set(c for c in cols.values() if c) | ({1} if isinstance(cellv(sh, p["head_row"] + 1, 1), (int, float)) else set()))
        for r in range(p["head_row"] + 1, p["total_row"]):
            dv = cellv(sh, r, cols["desc"])
            if isinstance(dv, str) and re.search(r"advance|mobili[sz]ation|down\s*payment", dv, re.I):
                continue                                    # the advance received: kept
            av = cellv(sh, r, cols["amount"]) if cols.get("amount") else None
            if isinstance(dv, str) and re.search(r"[A-Za-z]", dv) and not re.search(r"\d", dv) and av in (None, "", "-"):
                continue                                    # a label of the table ("Previous Payments"): kept
            for c in cs:
                if cellv(sh, r, c) not in (None, ""):
                    put(sh, r, c, "")
    # authority fees (01/12/2026): the template holds none (taken out on uploading, fees_out); the lines found in the
    # file go on IPA 1 as THIS bill's only when the person said so. Nothing is claimed in earlier bills.
    moved = (model.get("moved_fees") or []) if "moved_fees" in model else None
    add = bool(model.get("moved_fees_add"))
    for t in mp.get("fees", []):
        sh = t["sheet"]
        s = sheets[sh]
        hid = set(s.get("hidden_rows") or [])
        cols = t["cols"]
        if moved is None:                                   # a template read before 01/12/2026: its lines are in it
            lines = [] if not figures else [{"desc": cellv(sh, r, cols["desc"]), "ref": cellv(sh, r, cols["ref"]), "amount": cellv(sh, r, cols["amount"])}
                                             for r in range(t["head_row"] + 1, t["total_row"]) if r not in hid
                                             and not fee_total_label(cellv(sh, r, cols["desc"]))
                                             and any(cellv(sh, r, cols[k]) not in (None, "") for k in ("desc", "ref", "amount"))
                                             and not (isinstance(cellv(sh, r, cols["desc"]), str) and FEE_HEAD_RE.match(cellv(sh, r, cols["desc"]))
                                                      and cellv(sh, r, cols["amount"]) in (None, ""))]
        else:
            lines = [x for x in moved if x.get("sheet", sh) == sh] if add else []
        tot_rows = {r for r in range(t["head_row"] + 1, t["total_row"]) if fee_total_label(cellv(sh, r, cols["desc"]))}
        for r in range(t["head_row"] + 1, t["total_row"]):     # every line emptied (earlier bills' too)
            if r in tot_rows:
                continue
            for c in cols.values():
                if c and cellv(sh, r, c) not in (None, ""):
                    put(sh, r, c, "")
        free = [r for r in range(t["head_row"] + 1, t["total_row"]) if r not in hid and r not in tot_rows]
        need = max(len(lines), 1)
        if len(free) < need:                                # more lines than rows: rows put in above the total
            at = (free[-1] + 1) if free else t["head_row"] + 1
            n = need - len(free)
            inputs[sh] = shift_inputs(inputs.get(sh, {}), sh, at, n)
            inputs[sh].setdefault("_rows", []).append([at, n, [free[-1] if free else t["head_row"] + 1] * 2, {"kind": "line"}])   # the total takes them in
            free += list(range(at, at + n))
        for r, ln in zip(free, lines):
            for k in ("desc", "ref", "amount"):
                if cols.get(k) and ln.get(k) not in (None, ""):
                    put(sh, r, cols[k], ln[k])
        extra = free[need:]                                 # one empty line kept to type in when there is none
        if extra:
            inputs.setdefault(sh, {})["_hide"] = sorted(set(inputs.get(sh, {}).get("_hide") or []) | set(extra))
    return inputs


def roll_over(model, prev_inputs, prev_values, today=None):
    """The next month's typed cells from last month's: Previous % = last Total %, Total % stays (to be changed),
    the bill no. moves on, the issue date is today, last bill goes on the previous payments as a line to complete.
    Remarks are kept, unless last bill was marked "Clear remarks for next bill"."""
    inputs = {k: dict(v) for k, v in (prev_inputs or {}).items()}
    if ((prev_inputs or {}).get("_opts") or {}).get("clear_remarks"):
        for s in model["sheets"]:
            rc = remarks_cols(s, model.get("styles"))
            for c, (r0, r1) in rc.items():
                for r in range(r0, r1 + 1):
                    k = f"{r},{c}"
                    if k in inputs.get(s["name"], {}) or (s["cells"].get(k) or {}).get("v") not in (None, ""):
                        inputs.setdefault(s["name"], {})[k] = ""
        inputs["_opts"] = {kk: vv for kk, vv in (inputs.get("_opts") or {}).items() if kk != "clear_remarks"}
        if not inputs["_opts"]:
            inputs.pop("_opts")
    mp = model["map"]
    for t in mp["progress"]:
        sh = t["sheet"]
        vals = prev_values.get(sh, {})
        for ln in t["lines"]:
            tot = vals.get(f"{ln['r']},{t['tot_c']}")
            if isinstance(tot, (int, float)):
                inputs.setdefault(sh, {})[f"{ln['r']},{t['prev_c']}"] = float(tot)
                if ln["typed_total"]:
                    inputs[sh][f"{ln['r']},{t['tot_c']}"] = float(tot)
                elif ln.get("how") == "cur" and t.get("cur_c"):
                    inputs[sh][f"{ln['r']},{t['cur_c']}"] = 0.0          # Total = Previous + Current: nothing done yet this month
    if mp.get("bill_no"):
        b = mp["bill_no"]
        cur = prev_values.get(b["sheet"], {}).get(f"{b['r']},{b['c']}")
        inputs.setdefault(b["sheet"], {})[f"{b['r']},{b['c']}"] = bill_no_next(cur)
    if mp.get("issue_date"):
        d = mp["issue_date"]
        inputs.setdefault(d["sheet"], {})[f"{d['r']},{d['c']}"] = date_input(model, today or _dt.date.today())
    # last month's bill goes on the previous payments as a line - its amount is typed when the money comes in
    if mp.get("payments") and mp.get("bill_no"):
        b = mp["bill_no"]
        last_no = prev_values.get(b["sheet"], {}).get(f"{b['r']},{b['c']}")
        last_date = prev_values.get(mp["issue_date"]["sheet"], {}).get(f"{mp['issue_date']['r']},{mp['issue_date']['c']}") if mp.get("issue_date") else None
        p = mp["payments"][0]; sh = p["sheet"]; cols = p["cols"]
        s = next(x for x in model["sheets"] if x["name"] == sh)
        n = strip_rev(general(last_no))
        def cellv(r, c):
            k = f"{r},{c}"
            if k in inputs.get(sh, {}):
                return inputs[sh][k]
            x = s["cells"].get(k)
            return None if not x else (x.get("v") if "v" in x else ("=" + x["f"] if "f" in x else None))
        # every line of the table - a spare row hidden in the workbook is shown once it is filled (shown_rows)
        rows = list(range(p["head_row"] + 1, p["total_row"]))
        def num_of(r):
            """The bill no. a payment line names ("Payment Application No 2 ", "IPA 08", "Payment Certificate No.02")."""
            dv = cellv(r, cols["desc"])
            if not isinstance(dv, str) or not re.search(r"[A-Za-z]", dv):
                return None
            m_ = bill_num_match(strip_rev(dv))
            return int(m_.group(0)) if m_ else None
        # the workbook's own way of naming a bill on this list (the last line that names one): IPA 08 -> IPA 09
        style = None
        for r in rows:
            dv = cellv(r, cols["desc"])
            if num_of(r) is not None and re.search(r"(payment|ipa|ipc|bill|certificate|application)", dv, re.I):
                style = strip_rev(dv.strip())
        def name_for(no):
            if not no or not re.match(r"^\d", no):
                return no                                   # "Pre Final Bill" by its name
            if style:
                m_ = bill_num_match(style)
                if m_:
                    return style[:m_.start()] + str(int(no)).zfill(len(m_.group(0))) + style[m_.end():]
            return f"Payment Application No {no}"
        label = name_for(n) if n else ""
        n_int = int(n) if re.fullmatch(r"\d+", n or "") else None
        def is_bill(r, no_int, lab):
            if no_int is not None:
                return num_of(r) == no_int
            dv = cellv(r, cols["desc"])
            return bool(lab) and isinstance(dv, str) and re.sub(r"\s+", " ", dv.strip().lower()) == lab.lower()
        already = next((r for r in rows if is_bill(r, n_int, label)), None)
        # the line for last month's bill is already there (typed ahead in the workbook): give it its submitted date
        if already and cols.get("submitted") and isinstance(last_date, (int, float)) and cellv(already, cols["submitted"]) in (None, ""):
            inputs.setdefault(sh, {})[f"{already},{cols['submitted']}"] = float(last_date)
        # a line typed ahead for THIS bill (no money on it) is not a previous payment: cleared on this bill
        nn = strip_rev(general(bill_no_next(last_no)))
        nn_int = int(nn) if re.fullmatch(r"\d+", nn or "") else None
        for r in rows:
            if nn_int is not None and num_of(r) == nn_int and cellv(r, cols["amount"]) in (None, "", 0):
                for c in cols.values():
                    if cellv(r, c) not in (None, ""):
                        inputs.setdefault(sh, {})[f"{r},{c}"] = ""
                if isinstance(cellv(r, 1), (int, float)) and 1 not in cols.values():
                    inputs.setdefault(sh, {})[f"{r},1"] = ""
        if label and not already:
            # the first free line after the last one used (never a hidden placeholder, never above earlier bills)
            def free(r):
                dv, av = cellv(r, cols["desc"]), cellv(r, cols["amount"])
                # empty, or a blank template line ("Payment Application No") with no money on it
                return av in (None, "", 0) and (dv in (None, "") or bool(re.match(r"^\s*payment\s+(application|certificate)\s+no\.?\s*$", str(dv), re.I)))
            used = [r for r in rows if not free(r)]
            after = [r for r in rows if (not used or r > used[-1]) and free(r)]
            spot = (after or [r for r in rows if free(r)] or [None])[0]
            if spot is not None:
                inputs.setdefault(sh, {})[f"{spot},{cols['desc']}"] = label
                if cols.get("submitted") and isinstance(last_date, (int, float)):
                    inputs[sh][f"{spot},{cols['submitted']}"] = float(last_date)
    # payments to authorities: last month's lines are hidden (kept in the file), and a heading for this bill with
    # one empty line is put in above the total, ready to type - as the office does in Excel
    label_new = None
    if mp.get("bill_no"):
        b = mp["bill_no"]
        label_new = general(inputs.get(b["sheet"], {}).get(f"{b['r']},{b['c']}", "")).strip()
    for t in mp.get("fees", []):
        sh = t["sheet"]
        s = next(x for x in model["sheets"] if x["name"] == sh)
        hid = set(s.get("hidden_rows") or []) | set(int(x) for x in inputs.get(sh, {}).get("_hide") or [])
        vis = [r for r in range(t["head_row"] + 1, t["total_row"]) if r not in hid]
        def has(r):
            return any(inputs.get(sh, {}).get(f"{r},{c}") not in (None, "") or (s["cells"].get(f"{r},{c}") or {}).get("v") not in (None, "")
                       for c in (t["cols"]["desc"], t["cols"]["ref"], t["cols"]["amount"]))
        desc_of = lambda r: inputs.get(sh, {}).get(f"{r},{t['cols']['desc']}", (s["cells"].get(f"{r},{t['cols']['desc']}") or {}).get("v"))
        filled = [r for r in vis if has(r) and not fee_total_label(desc_of(r))]
        if not filled:
            continue
        inp = inputs.setdefault(sh, {})
        inp["_hide"] = sorted((hid - set(s.get("hidden_rows") or [])) | set(filled))
        # new rows go in after the last line of last month's bill (before the empty row kept above the total) - and
        # below every earlier bill's line, hidden or not, so this bill's sub-total never takes them in (04/12/2026)
        last_any = max([r for r in range(t["head_row"] + 1, t["total_row"]) if has(r) and not fee_total_label(desc_of(r))] or [filled[-1]])
        at = max(filled[-1], last_any) + 1
        heads = [r for r in filled if (inputs.get(sh, {}).get(f"{r},{t['cols']['amount']}") in (None, "") and (s["cells"].get(f"{r},{t['cols']['amount']}") or {}).get("v") in (None, ""))]
        datas = [r for r in filled if r not in heads]
        like = [heads[-1] if heads else filled[-1], datas[-1] if datas else filled[-1]]
        inputs[sh] = shift_inputs(inp, sh, at, 2)
        inputs[sh].setdefault("_rows", []).append([at, 2, like])
        hc, ac = t["cols"]["desc"], t["cols"]["amount"]
        inputs[sh][f"{at},{hc}"] = f"IPA {label_new}" if label_new else "This bill"
        # the sub-total counts this bill's lines only (the office rewrites it each month in Excel)
        tr = t["total_row"] + 2
        col = get_column_letter(ac)
        inputs[sh][f"{tr},{ac}"] = f"=SUM({col}{at}:{col}{tr - 1})"
    return inputs


ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()


def _words(n, use_and=False):
    """A whole number in English words; use_and: the British "two hundred and nineteen"."""
    n = int(n)
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10 - 2] + ("-" + ONES[n % 10] if n % 10 else "")
    if n < 1000:
        r = n % 100
        return ONES[n // 100] + " hundred" + (((" and " if use_and else " ") + _words(r, use_and)) if r else "")
    for div, name in ((10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand")):
        if n >= div:
            r = n % div
            return _words(n // div, use_and) + " " + name + (((" and " if use_and and r < 100 else " ") + _words(r, use_and)) if r else "")
    return str(n)


_NW = sorted("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
             "eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand million billion".split(), key=len, reverse=True)
NUMWORD = r"\b(?:" + "|".join(_NW) + r")\b"
# the run of words that is the figure: number words joined by spaces, hyphens and "and", with any "... fils" part
_RUN = re.compile(NUMWORD + r"(?:(?:\s+|-|\s+and\s+)" + NUMWORD + r")*(?:\s+(?:and\s+)?" + NUMWORD + r"(?:(?:\s+|-)" + NUMWORD + r")*\s+fils\b)?", re.I)


def _case_like(body, sample):
    """Write the words in the case the format writes them: ALL CAPS, Title Case or lower case."""
    letters = re.sub(r"[^A-Za-z]", "", sample)
    if letters and letters.isupper():
        return body.upper()
    if sample[:1].isupper():
        t = " ".join(w.capitalize() if w.lower() not in ("and",) else "and" for w in body.split(" "))
        return re.sub(r"-([a-z])", lambda m: "-" + m.group(1).upper(), t)
    return body.lower()


def amount_words(v, upper=None, like=""):
    """The figure in words, written exactly the way the format writes it - its words before and after the figure
    kept, the same case, hyphens ("fifty-three") or not, "hundred and" or not:
    "(DIRHAMS EIGHT HUNDRED SEVENTY EIGHT THOUSAND TWO HUNDRED AND NINETEEN Only)"."""
    v = round(float(v or 0), 2)
    neg = v < 0                                       # the bill comes out below nothing: "MINUS ..." (never an error)
    v = abs(v)
    d, f = int(v), int(round((v - int(v)) * 100))
    if f == 100:
        d, f = d + 1, 0
    like = like or ""
    hyphen = bool(re.search(NUMWORD + r"-" + NUMWORD, like, re.I)) or not re.search(NUMWORD, like, re.I)
    use_and = bool(re.search(r"\b(hundred|thousand|million)\s+and\b", like, re.I))
    def w(n):
        # "and" only before the last part, as the consultants write it: "... thousand two hundred and nineteen"
        t = _words(n)
        if use_and and n >= 100 and n % 100:
            head, tail = _words(n - n % 100), _words(n % 100)
            t = head + " and " + tail
        return t if hyphen else t.replace("-", " ")
    body = ("minus " if neg else "") + w(d) + ((" and " + w(f) + " fils") if f else "")
    runs = list(_RUN.finditer(like))
    if runs:
        m = max(runs, key=lambda x: len(x.group(0)))          # the figure is the longest run of number words
        out = like[:m.start()] + _case_like(body, m.group(0)) + like[m.end():]
    else:
        out = "(Dirhams " + _case_like(body, "Title") + " Only)"
        if upper:
            out = out.upper()
    return out


def with_words(model, inputs):
    """The amount in words under the total due, written from the figure (it is text in the format)."""
    b = Book(model, inputs)
    out = {k: dict(v) for k, v in (inputs or {}).items()}
    for w in model["map"].get("words", []):
        v = b.value(w["of"]["sheet"], w["of"]["r"], w["of"]["c"])
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            like = _text(next(s for s in model["sheets"] if s["name"] == w["sheet"]), w["r"], w["c"])
            try:
                out.setdefault(w["sheet"], {})[f"{w['r']},{w['c']}"] = amount_words(v, w.get("upper", True), like)
            except Exception:
                pass                                  # the words are left as they were rather than stop the bill saving
    return out


# ============================================================================ the bill out as Excel

def _esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _unesc(t):
    return str(t).replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&amp;", "&")



def _num_txt(v):
    v = float(v)
    return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)


def _attrs_without(attrs, *names):
    for n in names:
        attrs = re.sub(r'\s%s="[^"]*"' % n, "", attrs)
    return attrs


def _typed_cell(attrs, v):
    """A <c> holding a typed value (number, or text as an inline string). attrs keeps r= and s= (the look)."""
    a = _attrs_without(attrs, "t")
    if v is None or v == "":
        return f"<c{a}/>"
    if isinstance(v, bool):
        return f'<c{a} t="b"><v>{1 if v else 0}</v></c>'
    if isinstance(v, (int, float)):
        return f"<c{a}><v>{_num_txt(v)}</v></c>"
    return f'<c{a} t="inlineStr"><is><t xml:space="preserve">{_esc(v)}</t></is></c>'


def _cached(attrs, fxml, v):
    """A formula cell with this month's figure as its cached value."""
    a = _attrs_without(attrs, "t")
    if isinstance(v, Err):
        return f'<c{a} t="e">{fxml}<v>{_esc(v.code)}</v></c>'
    if isinstance(v, bool):
        return f'<c{a} t="b">{fxml}<v>{1 if v else 0}</v></c>'
    if isinstance(v, (int, float)):
        return f"<c{a}>{fxml}<v>{repr(float(v))}</v></c>"
    if isinstance(v, str):
        return f'<c{a} t="str">{fxml}<v>{_esc(v)}</v></c>'
    return f"<c{a}>{fxml}</c>"


A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
IMG_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"


def _sig_anchor(p, r, c, dx, dy, cx, cy, rid, n):
    return (f'<{p}:oneCellAnchor><{p}:from><{p}:col>{c}</{p}:col><{p}:colOff>{dx}</{p}:colOff><{p}:row>{r}</{p}:row><{p}:rowOff>{dy}</{p}:rowOff></{p}:from>'
            f'<{p}:ext cx="{cx}" cy="{cy}"/><{p}:pic xmlns:a="{A_NS}" xmlns:r="{R_NS}"><{p}:nvPicPr><{p}:cNvPr id="{9000 + n}" name="Signature {n}"/>'
            f'<{p}:cNvPicPr><a:picLocks noChangeAspect="1"/></{p}:cNvPicPr></{p}:nvPicPr><{p}:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></{p}:blipFill>'
            f'<{p}:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></{p}:spPr></{p}:pic><{p}:clientData/></{p}:oneCellAnchor>')


def _sign_patches(model, signs):
    """Per drawing: {anchor index: new anchor xml or "" (taken off)}, new anchors, new media and relationships."""
    out, n = {}, 0
    for sp in signs or []:
        sh = next((x for x in model["sheets"] if x["name"] == sp["sheet"]), None)
        if not sh or not sh.get("images"):
            continue
        if sp["img"] is not None:
            im = sh["images"][sp["img"]]
        else:
            im = sh["images"][0]                       # a sheet with pictures already has its drawing: the new one goes in it
        dpath = im.get("drawing")
        if not dpath:
            continue
        d = out.setdefault(dpath, {"replace": {}, "add": [], "media": []})
        if sp["png"] is None:
            if sp["img"] is not None:
                d["replace"][im["anchor"]] = None
            continue
        n += 1
        rid, media = f"rIdInfSig{n}", f"xl/media/infsig{n}.png"
        d["media"].append((rid, media, sp["png"]))
        if sp["img"] is not None:
            box = sp.get("box") or {}
            d["replace"][im["anchor"]] = (im["r"], im["c"], im.get("dx", 0), im.get("dy", 0), box.get("cx") or im.get("cx") or 1143000, box.get("cy") or im.get("cy") or 381000, rid, n)
        else:
            pl = sp["place"]
            d["add"].append((pl["r"], pl["c"], pl["dx"], pl["dy"], pl["cx"], pl["cy"], rid, n))
    return out


VML_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing"


def _rels_path(p):
    d, f = p.rsplit("/", 1)
    return f"{d}/_rels/{f}.rels"


def _rels_owner(rp):
    d, f = rp.split("/_rels/")
    return f"{d}/{f[:-5]}"


def _add_rel(raw, rid, typ, target):
    rel = f'<Relationship Id="{rid}" Type="{typ}" Target="{target}"/>'
    if raw is None:
        return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + rel + "</Relationships>").encode("utf-8")
    x = raw.decode("utf-8")
    x = re.sub(rf'<Relationship[^>]*Id="{rid}"[^>]*/>', "", x)
    return x.replace("</Relationships>", rel + "</Relationships>").encode("utf-8")


def _patch_drawing(raw, patch):
    x = raw.decode("utf-8")
    m = re.search(r"<(\w+):wsDr\b", x)
    p = m.group(1) if m else "xdr"
    anchors = list(re.finditer(rf"<{p}:(twoCellAnchor|oneCellAnchor|absoluteAnchor)\b.*?</{p}:\1>", x, re.S))
    for i in sorted(patch["replace"], reverse=True):
        if i >= len(anchors):
            continue
        a = anchors[i]
        new = "" if patch["replace"][i] is None else _sig_anchor(p, *patch["replace"][i])
        x = x[:a.start()] + new + x[a.end():]
    if patch["add"]:
        end = x.rfind(f"</{p}:wsDr>")
        x = x[:end] + "".join(_sig_anchor(p, *a) for a in patch["add"]) + x[end:]
    return x.encode("utf-8")


def _patch_rels(raw, media, dpath):
    x = raw.decode("utf-8") if raw else f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"></Relationships>'
    add = "".join(f'<Relationship Id="{rid}" Type="{IMG_REL}" Target="../media/{m.rsplit("/", 1)[1]}"/>' for rid, m, _ in media)
    return x.replace("</Relationships>", add + "</Relationships>").encode("utf-8")


def write_xlsx(data: bytes, model, inputs, values, signs=None):
    """The original workbook with this month's typed cells written in and every formula's figure updated, and this
    bill's signatures in place of the format's. Everything else (pictures, page setup, styles, hidden sheets) is left
    exactly as it was."""
    for prefix, uri in NS.items():
        if prefix in ("m",):
            ET.register_namespace("", uri)
        else:
            ET.register_namespace(prefix, uri)
    zin = zipfile.ZipFile(io.BytesIO(data))
    paths = _sheet_paths(zin)
    by_path = {}
    for s in model["sheets"]:
        p = paths.get(s["name"])
        if p:
            by_path[p] = s
    out = io.BytesIO()
    zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    dpatch = _sign_patches(model, signs)
    stamps = stamp_sheets(model)
    for s in model["sheets"]:                        # the stamp comes off the sheet: it is printed in the footer instead
        if s["name"] not in stamps:
            continue
        for im in s.get("images", []):
            if is_stamp(im) and im.get("drawing") and im.get("anchor") is not None:
                d = dpatch.setdefault(im["drawing"], {"replace": {}, "add": [], "media": []})
                d["replace"].setdefault(im["anchor"], None)
    stamp_png = _stamp_png(next(iter(stamps.values()))) if stamps else None
    hf_rels = {}                                     # sheet path -> the vml drawing number
    for i, s in enumerate(model["sheets"]):
        if s["name"] in stamps and paths.get(s["name"]):
            hf_rels[paths[s["name"]]] = i + 1
    rels_of = {f'{d.rsplit("/", 1)[0]}/_rels/{d.rsplit("/", 1)[1]}.rels': d for d in dpatch}
    names = set(zin.namelist())
    ins = [(sh, int(x[0]), int(x[1]), x[2] if len(x) > 2 else None, row_opts(x)) for sh, inp in (inputs or {}).items() if isinstance(inp, dict) for x in (inp.get("_rows") or [])]
    draw_of = {}
    for s in model["sheets"]:
        for im in s.get("images", []):
            if im.get("drawing"):
                draw_of[im["drawing"]] = s["name"]
    for item in zin.infolist():
        raw = zin.read(item.filename)
        if item.filename in by_path:
            s = by_path[item.filename]
            if ins:
                xml = raw.decode("utf-8")
                for sh, r, n, like, op in ins:            # rows put in, in the order they were added
                    if sh == s["name"]:
                        xml = _xml_shift_attr(xml, r, n)
                        xml = _xml_insert_rows(xml, s, r, n, like)
                    def ff(m, sh=sh, r=r, n=n, op=op):
                        f = shift_formula(_unesc(m.group(2)), s["name"], sh, r, n)
                        if op.get("kind") == "line":
                            f = grow_ranges(f, s["name"], sh, r, n)
                        return "<f" + m.group(1) + ">" + _esc(f) + "</f>"
                    xml = re.sub(r"<f\b([^>]*)>(.*?)</f>", ff, xml, flags=re.S)
                raw = xml.encode("utf-8")
            inp_s = (inputs or {}).get(s["name"], {})
            new = {k: ("=" + c["f"]) if "f" in c else c.get("v") for k, c in s["cells"].items() if c.get("new")}
            if new:                                       # the formulas of lines put in on the bill
                inp_s = dict(new, **inp_s)
            if (model.get("_restyled") or {}).get(s["name"]):    # previous-payment lines drawn like the first one
                raw = _xml_restyle_rows(raw.decode("utf-8"), model["_restyled"][s["name"]]).encode("utf-8")
            raw = _patch_sheet(raw, s, inp_s, values.get(s["name"], {}), shown_rows(model, s["name"], inputs))
            if item.filename in hf_rels:
                raw = _legacy_hf(_hf_stamp(raw.decode("utf-8")), "rIdInfStampHF").encode("utf-8")
        elif item.filename == "xl/workbook.xml":
            raw = _full_calc(raw, bool(model.get("precision_shown")))
            if ins:
                xml = raw.decode("utf-8")
                for sh, r, n, _l, _o in ins:
                    def dn(m, sh=sh, r=r, n=n):
                        return m.group(1) + _esc(shift_formula(_unesc(m.group(2)), "", sh, r, n)) + "</definedName>"
                    xml = re.sub(r"(<definedName\b[^>]*>)(.*?)</definedName>", dn, xml, flags=re.S)
                raw = xml.encode("utf-8")
        elif ins and item.filename in draw_of and item.filename not in dpatch:
            xml = raw.decode("utf-8")
            for sh, r, n, _l, _o in ins:
                if sh == draw_of[item.filename]:
                    xml = re.sub(r"<xdr:row>(\d+)</xdr:row>", lambda m: m.group(0) if int(m.group(1)) + 1 < r else f"<xdr:row>{int(m.group(1)) + n}</xdr:row>", xml)
            raw = xml.encode("utf-8")
        elif item.filename == "xl/calcChain.xml":
            continue                                   # Excel rebuilds it
        elif item.filename in dpatch:
            if ins and item.filename in draw_of:       # rows put in move the pictures below them first
                xml = raw.decode("utf-8")
                for sh, r, n, _l, _o in ins:
                    if sh == draw_of[item.filename]:
                        xml = re.sub(r"<xdr:row>(\d+)</xdr:row>", lambda m: m.group(0) if int(m.group(1)) + 1 < r else f"<xdr:row>{int(m.group(1)) + n}</xdr:row>", xml)
                raw = xml.encode("utf-8")
            raw = _patch_drawing(raw, dpatch[item.filename])
        elif item.filename in {_rels_path(p) for p in hf_rels}:
            raw = _add_rel(raw, "rIdInfStampHF", VML_REL, f"../drawings/vmlDrawingInfStamp{hf_rels[_rels_owner(item.filename)]}.vml")
        elif item.filename in rels_of:
            raw = _patch_rels(raw, dpatch[rels_of[item.filename]]["media"], rels_of[item.filename])
        elif item.filename == "[Content_Types].xml":
            if (dpatch or stamps) and b'Extension="png"' not in raw:
                raw = raw.replace(b"<Default ", b'<Default Extension="png" ContentType="image/png"/><Default ', 1)
            if stamps and b'Extension="vml"' not in raw:
                raw = raw.replace(b"<Default ", b'<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/><Default ', 1)
        zout.writestr(item, raw)
    for sp, n in hf_rels.items():
        if _rels_path(sp) not in names:
            zout.writestr(_rels_path(sp), _add_rel(None, "rIdInfStampHF", VML_REL, f"../drawings/vmlDrawingInfStamp{n}.vml"))
        zout.writestr(f"xl/drawings/vmlDrawingInfStamp{n}.vml", _stamp_vml(n))
        zout.writestr(f"xl/drawings/_rels/vmlDrawingInfStamp{n}.vml.rels", _add_rel(None, "rId1", IMG_REL, "../media/infstamp.png"))
    if hf_rels:
        zout.writestr("xl/media/infstamp.png", stamp_png)
    for rp, d in rels_of.items():
        if rp not in names and dpatch[d]["media"]:
            zout.writestr(rp, _patch_rels(None, dpatch[d]["media"], d))
    for d in dpatch.values():
        for rid, media, png in d["media"]:
            zout.writestr(media, png)
    zout.close()
    # the content types and relationships must not point at the removed calcChain
    res = _xlsx_dates(_drop_calcchain_refs(out.getvalue()))   # DD/MM/YYYY - before the office's own formats
    if any(isinstance(v, dict) and any(v.get(k) for k in FMT_EXTRA) for v in (inputs or {}).values()):
        res = _xlsx_apply_fmt(res, model, inputs)
    try:
        res = _xlsx_a4(res, model, inputs)                # printing from Excel matches the app: A4, fit to width ...
    except Exception as e:                               # never lose the file over its print set-up
        print("A4 set-up not written to the Excel file:", e)
    return res


def _xlsx_a4(data, model, inputs):
    """Each worksheet's print set-up as the app prints it: A4 (paperSize 9), its orientation, fit to 1 page wide
    (fitToHeight 0), the margins, centred, the header rows repeated (Print_Titles), the print area, and the footer
    where the consultant has none."""
    import est_bills_render as BR
    zin = zipfile.ZipFile(io.BytesIO(data))
    paths = _sheet_paths(zin)
    wb = zin.read("xl/workbook.xml").decode("utf-8")
    order = [ _unesc(m.group(1)) for m in re.finditer(r'<sheet\b[^>]*\bname="([^"]*)"', wb)]
    title = model.get("_title") or ""
    bill = model.get("_bill") or title
    new_sheets, names = {}, []
    for s in model["sheets"]:
        p = paths.get(s["name"])
        if not p or s["name"] not in order or not s.get("visible", True):
            continue
        pr = s.get("print") or {}
        pl = None
        try:
            pl = BR.page_plan(model, s, inputs, None)
            land = pl["pw"] > pl["ph"]
        except Exception:
            land = bool(pr.get("landscape"))
        xml = zin.read(p).decode("utf-8")
        mg = pr.get("m") or [10 / 25.4, 10 / 25.4, 15 / 25.4, 15 / 25.4, 8 / 25.4, 8 / 25.4]
        fit_w, fit_h = (1, 1) if pr.get("fh") == 1 else (1, 0)
        po = '<printOptions horizontalCentered="1"/>'
        pm = f'<pageMargins left="{mg[0]:.4f}" right="{mg[1]:.4f}" top="{mg[2]:.4f}" bottom="{mg[3]:.4f}" header="{mg[4]:.4f}" footer="{mg[5]:.4f}"/>'
        fixed = pl is not None and pl.get("fixed")           # his page breaks: the scale that keeps each block on its page
        if fixed:
            pst = f'<pageSetup paperSize="9" orientation="{"landscape" if land else "portrait"}" scale="{max(10, min(100, int(round(pl["sc"] * 98))))}"/>'
        elif pr.get("fit", True):
            pst = f'<pageSetup paperSize="9" orientation="{"landscape" if land else "portrait"}" fitToWidth="{fit_w}" fitToHeight="{fit_h}"/>'
        else:
            pst = f'<pageSetup paperSize="9" orientation="{"landscape" if land else "portrait"}" scale="{int(pr.get("scale") or 100)}"/>'
        foot = "<oddFooter>" + _esc(f"&L{bill}&C&A&RPage &P of &N") + "</oddFooter>"
        m_hf = re.search(r"<headerFooter\b[^>]*>(.*?)</headerFooter>", xml, re.S)
        has_hf = bool(m_hf) and bool(re.search(r"<(oddHeader|firstHeader|evenHeader)>[^<]+", m_hf.group(1)))
        if has_hf:                                       # his header stays, the footer is the app's on every sheet
            inner = re.sub(r"<(odd|even|first)Footer>.*?</(odd|even|first)Footer>", "", m_hf.group(1), flags=re.S) + foot
            hfx = re.sub(r"\s(differentOddEven|differentFirst)=\"[^\"]*\"", "", m_hf.group(0)[:m_hf.start(1) - m_hf.start()]) + inner + "</headerFooter>"
        else:
            hfx = "<headerFooter>" + foot + "</headerFooter>"
        for tag in ("printOptions", "pageMargins", "pageSetup", "headerFooter"):
            xml = re.sub(r"<%s\b[^>]*?(?:/>|>.*?</%s>)" % (tag, tag), "", xml, flags=re.S)
        block = po + pm + pst + hfx
        if True:
            m = re.search(r"<(rowBreaks|colBreaks|customProperties|cellWatches|ignoredErrors|smartTags|drawing|legacyDrawing|legacyDrawingHF|picture|oleObjects|controls|webPublishItems|tableParts|extLst)\b|</worksheet>", xml)
            xml = xml[:m.start()] + block + xml[m.start():]
        if pr.get("carried"):                            # his "carried to collection" rows end a page in Excel too
            have = {int(x) for x in re.findall(r'<brk\b[^>]*\bid="(\d+)"', (re.search(r"<rowBreaks\b.*?</rowBreaks>", xml, re.S) or re.search(r"$^", "")).group(0) if re.search(r"<rowBreaks\b.*?</rowBreaks>", xml, re.S) else "")}
            allb = sorted(have | {int(r) for r in pr["carried"]})
            rbx = f'<rowBreaks count="{len(allb)}" manualBreakCount="{len(allb)}">' + "".join(f'<brk id="{x}" max="16383" man="1"/>' for x in allb) + "</rowBreaks>"
            if re.search(r"<rowBreaks\b", xml):
                xml = re.sub(r"<rowBreaks\b[^>]*?(?:/>|>.*?</rowBreaks>)", rbx, xml, count=1, flags=re.S)
            else:
                m2 = re.search(r"<(colBreaks|customProperties|cellWatches|ignoredErrors|smartTags|drawing|legacyDrawing|legacyDrawingHF|picture|oleObjects|controls|webPublishItems|tableParts|extLst)\b|</worksheet>", xml)
                xml = xml[:m2.start()] + rbx + xml[m2.start():]
        if pl is not None and pl.get("soft") is not None:   # printed full width: the pages end where the app's do
            rbx = f'<rowBreaks count="{len(pl["soft"])}" manualBreakCount="{len(pl["soft"])}">' + "".join(f'<brk id="{x}" max="16383" man="1"/>' for x in pl["soft"]) + "</rowBreaks>"
            if re.search(r"<rowBreaks\b", xml):
                xml = re.sub(r"<rowBreaks\b[^>]*?(?:/>|>.*?</rowBreaks>)", rbx, xml, count=1, flags=re.S)
            else:
                m2 = re.search(r"<(colBreaks|customProperties|cellWatches|ignoredErrors|smartTags|drawing|legacyDrawing|legacyDrawingHF|picture|oleObjects|controls|webPublishItems|tableParts|extLst)\b|</worksheet>", xml)
                xml = xml[:m2.start()] + rbx + xml[m2.start():]
        # fit to page needs the sheet's own switch
        if fixed:
            xml = re.sub(r"<pageSetUpPr\b[^>]*/>", "", xml, count=1)
        elif pr.get("fit", True):
            if re.search(r"<pageSetUpPr\b", xml):
                xml = re.sub(r"<pageSetUpPr\b[^>]*/>", '<pageSetUpPr fitToPage="1"/>', xml, count=1)
            elif re.search(r"<sheetPr\b[^>]*/>", xml):
                xml = re.sub(r"<sheetPr\b([^>]*)/>", r'<sheetPr\1><pageSetUpPr fitToPage="1"/></sheetPr>', xml, count=1)
            elif re.search(r"<sheetPr\b[^>]*>", xml):
                xml = re.sub(r"(<sheetPr\b[^>]*>)", r"\1", xml, count=1)
                xml = re.sub(r"(</sheetPr>)", '<pageSetUpPr fitToPage="1"/>' + r"\1", xml, count=1)
            else:
                xml = re.sub(r"(<worksheet\b[^>]*>)", r'\1<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>', xml, count=1)
        new_sheets[p] = xml
        q = "'" + s["name"].replace("'", "''") + "'"
        idx = order.index(s["name"])
        t = pr.get("titles")
        if t:
            names.append((idx, "_xlnm.Print_Titles", f"{q}!${int(t[0])}:${int(t[1])}"))
        a = s.get("print_area") or [1, 1, s.get("maxr", 1), s.get("maxc", 1)]
        names.append((idx, "_xlnm.Print_Area", f"{q}!${get_column_letter(a[1])}${a[0]}:${get_column_letter(a[3])}${a[2]}"))
    if names:
        for idx, nm, ref in names:
            wb = re.sub(r'<definedName\b[^>]*name="%s"[^>]*localSheetId="%d"[^>]*>.*?</definedName>' % (re.escape(nm), idx), "", wb, flags=re.S)
            wb = re.sub(r'<definedName\b[^>]*localSheetId="%d"[^>]*name="%s"[^>]*>.*?</definedName>' % (idx, re.escape(nm)), "", wb, flags=re.S)
        add = "".join(f'<definedName name="{nm}" localSheetId="{idx}">{_esc(ref)}</definedName>' for idx, nm, ref in names)
        if "<definedNames>" in wb:
            wb = wb.replace("<definedNames>", "<definedNames>" + add, 1)
        elif re.search(r"<definedNames\s*/>", wb):
            wb = re.sub(r"<definedNames\s*/>", "<definedNames>" + add + "</definedNames>", wb, count=1)
        else:
            wb = re.sub(r"(</sheets>)", r"\1<definedNames>" + add.replace("\\", "\\\\") + "</definedNames>", wb, count=1)
    out = io.BytesIO(); zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        raw = zin.read(item.filename)
        if item.filename in new_sheets:
            raw = new_sheets[item.filename].encode("utf-8")
        elif item.filename == "xl/workbook.xml":
            raw = wb.encode("utf-8")
        zout.writestr(item, raw)
    zout.close()
    return out.getvalue()


def _xlsx_apply_fmt(data, model, inputs):
    """The office's formatting from the Sheets step written into the Excel file: a font made for each new
    size / bold / italic / underline (styles.xml), the cells pointed at it, row heights set."""
    zin = zipfile.ZipFile(io.BytesIO(data))
    paths = _sheet_paths(zin)
    sty = zin.read("xl/styles.xml").decode("utf-8")
    fonts_m = re.search(r"<fonts\b[^>]*>(.*?)</fonts>", sty, re.S)
    xfs_m = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", sty, re.S)
    if not fonts_m or not xfs_m:
        return data
    fonts = re.findall(r"<font\b[^>]*/>|<font\b[^>]*>.*?</font>", fonts_m.group(1), re.S)
    bds_m = re.search(r"<borders\b[^>]*>(.*?)</borders>", sty, re.S)
    borders = re.findall(r"<border\b[^>]*/>|<border\b[^>]*>.*?</border>", bds_m.group(1), re.S) if bds_m else ["<border><left/><right/><top/><bottom/><diagonal/></border>"]
    xfs = re.findall(r"<xf\b[^>]*/>|<xf\b[^>]*>.*?</xf>", xfs_m.group(1), re.S)
    n_fonts0, n_xfs0 = len(fonts), len(xfs)
    made = {}
    # number formats: Excel's own built-in ids, else one added to <numFmts> (164 and up)
    BUILTIN = {"General": 0, "0": 1, "0.00": 2, "#,##0": 3, "#,##0.00": 4, "0%": 9, "0.00%": 10}
    nfs_m = re.search(r"<numFmts\b[^>]*>(.*?)</numFmts>", sty, re.S)
    have_nf = {_unesc(m.group(2)): int(m.group(1)) for m in re.finditer(r'<numFmt\b[^>]*numFmtId="(\d+)"[^>]*formatCode="([^"]*)"', nfs_m.group(1) if nfs_m else "")}
    have_nf.update({_unesc(m.group(1)): int(m.group(2)) for m in re.finditer(r'<numFmt\b[^>]*formatCode="([^"]*)"[^>]*numFmtId="(\d+)"', nfs_m.group(1) if nfs_m else "")})
    new_nf = []
    def numfmt_id(code):
        if code in BUILTIN:
            return BUILTIN[code]
        if code in have_nf:
            return have_nf[code]
        i = max([163] + list(have_nf.values())) + 1
        have_nf[code] = i; new_nf.append((i, code))
        return i
    CREF = re.compile(r'<c\b[^>]*?\br="([A-Z]+)(\d+)"[^>]*?(?:/>|>.*?</c>)', re.S)
    def col_n(a):
        n = 0
        for ch in a:
            n = n * 26 + ord(ch) - 64
        return n
    def set_align(xf, attrs):
        xf = re.sub(r'\sapplyAlignment="[^"]*"', "", xf).replace("<xf ", '<xf applyAlignment="1" ', 1)
        if "<alignment" not in xf:
            xf = (xf[:-2] + "><alignment/></xf>") if xf.endswith("/>") else xf.replace("</xf>", "<alignment/></xf>")
        al = re.search(r"<alignment\b[^>]*/>", xf).group(0)
        al2 = al
        for a, v in attrs.items():
            al2 = re.sub(r'\s%s="[^"]*"' % a, "", al2)
            if v not in (None, "", 0, False):
                al2 = al2.replace("<alignment", f'<alignment {a}="{v}"', 1)
        return xf.replace(al, al2)
    FONT_KEYS = FMT_KEYS + ("font", "fc")
    def xf_with(xi, f):
        xi = xi if 0 <= xi < len(xfs) else 0
        nf_ = f.get("nf") if isinstance(f.get("nf"), str) and f.get("nf") else None
        al = {}
        if f.get("ha") in ALIGNS:
            al["horizontal"] = "right" if f["ha"] == "dec" else f["ha"]
        if f.get("va") in VALIGNS:
            al["vertical"] = f["va"]
        if "ind" in f:
            al["indent"] = int(f["ind"] or 0)
        if "wrap" in f:
            al["wrapText"] = "1" if f["wrap"] else ""
        fk = [a for a in FONT_KEYS if a in f]
        bdf = f.get("bd") if isinstance(f.get("bd"), dict) else None
        if not fk and not nf_ and not al and not bdf:
            return xi
        k = (xi, tuple((a, f.get(a)) for a in FONT_KEYS), nf_, tuple(sorted(al.items())), tuple(sorted((bdf or {}).items())), f.get("bdc"))
        if k in made:
            return made[k]
        xf = xfs[xi]
        if nf_:
            xf = re.sub(r'\s(numFmtId|applyNumberFormat)="[^"]*"', "", xf).replace("<xf ", f'<xf numFmtId="{numfmt_id(nf_)}" applyNumberFormat="1" ', 1)
        if al:
            xf = set_align(xf, al)
        if bdf:                                        # borders: the sides set on the bill, the others as they were
            bm = re.search(r'\bborderId="(\d+)"', xf)
            old_b = borders[int(bm.group(1))] if bm and int(bm.group(1)) < len(borders) else "<border/>"
            sides = {}
            for nm in ("left", "right", "top", "bottom", "diagonal"):
                mm_ = re.search(r"<%s\b[^>]*/>|<%s\b[^>]*>.*?</%s>" % (nm, nm, nm), old_b, re.S)
                sides[nm] = mm_.group(0) if mm_ else f"<{nm}/>"
            col = f.get("bdc") or "000000"
            for key_, nm in zip("lrtb", ("left", "right", "top", "bottom")):
                if key_ in bdf:
                    st_ = bdf[key_]
                    sides[nm] = f'<{nm} style="{st_}"><color rgb="FF{col}"/></{nm}>' if st_ else f"<{nm}/>"
            borders.append("<border>" + "".join(sides[n] for n in ("left", "right", "top", "bottom", "diagonal")) + "</border>")
            xf = re.sub(r'\s(borderId|applyBorder)="[^"]*"', "", xf).replace("<xf ", f'<xf borderId="{len(borders) - 1}" applyBorder="1" ', 1)
        if not fk:
            xfs.append(xf); made[k] = len(xfs) - 1
            return made[k]
        fm = re.search(r'\bfontId="(\d+)"', xf)
        fid = int(fm.group(1)) if fm else 0
        font = fonts[fid] if fid < len(fonts) else "<font/>"
        body = re.sub(r"^<font\b[^>]*?/?>|</font>$", "", font, flags=re.S) if not font.endswith("/>") else ""
        parts = {t: re.search(r"<%s\b[^>]*/>" % t, body) for t in ("b", "i", "strike", "u", "sz", "color", "name", "family", "charset", "scheme", "vertAlign", "outline", "shadow", "condense", "extend")}
        parts = {t: (m.group(0) if m else "") for t, m in parts.items()}
        if "b" in f:
            parts["b"] = "<b/>" if f["b"] else ""
        if "i" in f:
            parts["i"] = "<i/>" if f["i"] else ""
        if "u" in f:
            parts["u"] = "<u/>" if f["u"] else ""
        if "sz" in f:
            parts["sz"] = f'<sz val="{float(f["sz"]):g}"/>'
        if "fc" in f:
            parts["color"] = f'<color rgb="FF{str(f["fc"]).upper()}"/>' if f["fc"] else '<color theme="1"/>'
        if "font" in f and f["font"]:
            parts["name"] = f'<name val="{_esc(str(f["font"]))}"/>'
            parts["scheme"] = ""                       # a theme font would win over the name
        # Excel's order inside <font>
        order = ("b", "i", "strike", "condense", "extend", "outline", "shadow", "u", "vertAlign", "sz", "color", "name", "family", "charset", "scheme")
        fonts.append("<font>" + "".join(parts.get(t, "") for t in order) + "</font>")
        nf = len(fonts) - 1
        nxf = re.sub(r'\bfontId="\d+"', f'fontId="{nf}"', xf) if fm else xf.replace("<xf ", f'<xf fontId="{nf}" ', 1)
        nxf = nxf if 'applyFont="' in nxf else nxf.replace("<xf ", '<xf applyFont="1" ', 1)
        xfs.append(nxf)
        made[k] = len(xfs) - 1
        return made[k]
    mixed = {}
    def xf_mix(src, own):
        """The above cell's look (font, alignment, border) with this cell's own number format and fill."""
        if src == own:
            return own
        k = ("mix", src, own)
        if k in mixed:
            return mixed[k]
        a = xfs[src if src < len(xfs) else 0]; o = xfs[own if own < len(xfs) else 0]
        x = a
        for attr in ("numFmtId", "fillId", "applyNumberFormat", "applyFill"):
            ov = re.search(r'\b%s="([^"]*)"' % attr, o)
            x = re.sub(r'\s%s="[^"]*"' % attr, "", x)
            if ov:
                x = x.replace("<xf ", f'<xf {attr}="{ov.group(1)}" ', 1)
        xfs.append(x); mixed[k] = len(xfs) - 1
        made[k] = mixed[k]
        return mixed[k]
    new_sheets = {}
    for s in model["sheets"]:
        inp = (inputs or {}).get(s["name"]) or {}
        fm_, rh_ = inp.get("_fmt") or {}, inp.get("_rowh") or {}
        p = paths.get(s["name"])
        if not p or not any(inp.get(k) for k in FMT_EXTRA):
            continue
        xml = zin.read(p).decode("utf-8")
        if inp.get("_merge"):                          # merged blocks as the bill has them
            mc = "".join(f'<mergeCell ref="{get_column_letter(m[1])}{m[0]}:{get_column_letter(m[3])}{m[2]}"/>' for m in s.get("merges") or [])
            mcx = f'<mergeCells count="{len(s.get("merges") or [])}">{mc}</mergeCells>' if mc else ""
            if re.search(r"<mergeCells\b", xml):
                xml = re.sub(r"<mergeCells\b[^>]*?(?:/>|>.*?</mergeCells>)", mcx, xml, count=1, flags=re.S)
            elif mcx:
                xml = re.sub(r"(</sheetData>)", r"\1" + mcx.replace("\\", "\\\\"), xml, count=1)
        if inp.get("_colw"):                           # column widths: each column set on the bill on its own <col>
            cm = re.search(r"<cols>(.*?)</cols>", xml, re.S)
            cols_x = re.findall(r"<col\b[^>]*/>", cm.group(1)) if cm else []
            want_c = {int(c): float(w) for c, w in inp["_colw"].items()}
            out_c = []
            for cx in cols_x:
                a = int(re.search(r'\bmin="(\d+)"', cx).group(1)); z = int(re.search(r'\bmax="(\d+)"', cx).group(1))
                run = [c for c in range(a, z + 1) if c not in want_c]
                # split the range around the columns set on the bill
                start = None
                for c in range(a, z + 2):
                    if c <= z and c in run:
                        start = c if start is None else start
                    elif start is not None:
                        out_c.append(re.sub(r'\bmax="\d+"', f'max="{c - 1}"', re.sub(r'\bmin="\d+"', f'min="{start}"', cx))); start = None
            for c, w in want_c.items():
                out_c.append(f'<col min="{c}" max="{c}" width="{w:g}" customWidth="1"/>')
            out_c.sort(key=lambda x: int(re.search(r'\bmin="(\d+)"', x).group(1)))
            cx_all = "<cols>" + "".join(out_c) + "</cols>"
            xml = xml.replace(cm.group(0), cx_all) if cm else re.sub(r"(<sheetData\b)", cx_all + r"\1", xml, count=1)
        if inp.get("_brk"):                            # page breaks: Excel's own rowBreaks
            br = sorted((s.get("print") or {}).get("breaks") or [])
            rbx = (f'<rowBreaks count="{len(br)}" manualBreakCount="{len(br)}">' + "".join(f'<brk id="{x}" max="16383" man="1"/>' for x in br) + "</rowBreaks>") if br else ""
            if re.search(r"<rowBreaks\b", xml):
                xml = re.sub(r"<rowBreaks\b[^>]*?(?:/>|>.*?</rowBreaks>)", rbx, xml, count=1, flags=re.S)
            elif rbx:
                # after pageSetup / headerFooter, before drawing etc. (Excel's order)
                mm_ = re.search(r"(<headerFooter\b.*?(?:/>|</headerFooter>)|<pageSetup\b[^>]*/>|<pageMargins\b[^>]*/>|<printOptions\b[^>]*/>)(?!.*(<headerFooter\b|<pageSetup\b|<pageMargins\b|<printOptions\b))", xml, re.S)
                xml = (xml[:mm_.end()] + rbx + xml[mm_.end():]) if mm_ else xml.replace("</worksheet>", rbx + "</worksheet>")
        cur = {}
        for m in CREF.finditer(xml):
            sm = re.search(r'\bs="(\d+)"', re.match(r"<c\b[^>]*>", m.group(0)).group(0))
            cur[(int(m.group(2)), col_n(m.group(1)))] = int(sm.group(1)) if sm else 0
        # the format's style -> its place in the file, read off the cells the office did not format
        sid_xf = {}
        for k, c in s["cells"].items():
            r, cc = (int(x) for x in k.split(","))
            if k not in fm_ and (r, cc) in cur:
                sid_xf.setdefault(c.get("s", 0), cur[(r, cc)])
        want = {}
        for k, f in fm_.items():
            if not isinstance(f, dict):
                continue
            r, c = (int(x) for x in k.split(","))
            own = cur.get((r, c), 0)
            base = own
            if isinstance(f.get("s"), int) and f["s"] in sid_xf:
                base = xf_mix(sid_xf[f["s"]], own)
            want[(r, c)] = xf_with(base, f)
        def fix_row(m):
            row = m.group(0)
            rn = int(re.search(r'\br="(\d+)"', row).group(1))
            if str(rn) in rh_:
                head = re.match(r"<row\b[^>]*?/?>", row).group(0)
                h = f'{float(rh_[str(rn)]):g}'
                nh = re.sub(r'\bht="[\d.]+"', f'ht="{h}"', head) if 'ht="' in head else head.replace("<row ", f'<row ht="{h}" customHeight="1" ', 1)
                row = nh + row[len(head):]
            mine = {c: x for (r, c), x in want.items() if r == rn}
            if not mine:
                return row
            seen = set()
            def cfix(cm):
                c = col_n(cm.group(1)); seen.add(c)
                if c not in mine:
                    return cm.group(0)
                a = cm.group(0)
                op = re.match(r"<c\b[^>]*?(?=/?>)", a).group(0)
                op2 = re.sub(r'\bs="\d+"', f's="{mine[c]}"', op) if re.search(r'\bs="\d+"', op) else op + f' s="{mine[c]}"'
                return op2 + a[len(op):]
            row = CREF.sub(cfix, row)
            missing = sorted(c for c in mine if c not in seen)
            if missing:                                # empty cells the format had no <c> for: put them in, in order
                from openpyxl.utils import get_column_letter as gl
                if row.endswith("/>"):
                    row = row[:-2] + "></row>"
                for c in missing:
                    cell = f'<c r="{gl(c)}{rn}" s="{mine[c]}"/>'
                    after = [cm for cm in CREF.finditer(row) if col_n(cm.group(1)) > c]
                    if after:
                        row = row[:after[0].start()] + cell + row[after[0].start():]
                    else:
                        row = row[:row.rindex("</row>")] + cell + "</row>"
            return row
        xml = re.sub(r"<row\b[^>]*?/>|<row\b[^>]*>.*?</row>", fix_row, xml, flags=re.S)
        new_sheets[p] = xml
    if not made and not new_sheets:
        return data
    sty2 = sty[:fonts_m.start(1)] + "".join(fonts) + sty[fonts_m.end(1):]
    bm2 = re.search(r"<borders\b[^>]*>(.*?)</borders>", sty2, re.S)
    if bm2:
        sty2 = sty2[:bm2.start(1)] + "".join(borders) + sty2[bm2.end(1):]
        sty2 = re.sub(r'(<borders\b[^>]*?\bcount=")\d+"', lambda m: f'{m.group(1)}{len(borders)}"', sty2, count=1)
    if new_nf:
        add = "".join(f'<numFmt numFmtId="{i}" formatCode="{_esc(c)}"/>' for i, c in new_nf)
        nm2 = re.search(r"<numFmts\b[^>]*>(.*?)</numFmts>", sty2, re.S)
        if nm2:
            sty2 = sty2[:nm2.end(1)] + add + sty2[nm2.end(1):]
            sty2 = re.sub(r'(<numFmts\b[^>]*?\bcount=")\d+"', lambda m: f'{m.group(1)}{len(re.findall("<numFmt ", sty2))}"', sty2, count=1)
        elif re.search(r"<numFmts\b[^>]*/>", sty2):
            sty2 = re.sub(r"<numFmts\b[^>]*/>", lambda m: f'<numFmts count="{len(new_nf)}">{add}</numFmts>', sty2, count=1)
        else:
            sty2 = re.sub(r"(<styleSheet\b[^>]*>)", lambda m: m.group(1) + f'<numFmts count="{len(new_nf)}">{add}</numFmts>', sty2, count=1)
    sty2 = re.sub(r'(<fonts\b[^>]*?\bcount=")\d+"', lambda m: f'{m.group(1)}{len(fonts)}"', sty2, count=1)
    xm = re.search(r"<cellXfs\b[^>]*>(.*?)</cellXfs>", sty2, re.S)
    sty2 = sty2[:xm.start(1)] + "".join(xfs) + sty2[xm.end(1):]
    sty2 = re.sub(r'(<cellXfs\b[^>]*?\bcount=")\d+"', lambda m: f'{m.group(1)}{len(xfs)}"', sty2, count=1)
    out = io.BytesIO()
    zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        raw = zin.read(item.filename)
        if item.filename == "xl/styles.xml":
            raw = sty2.encode("utf-8")
        elif item.filename in new_sheets:
            raw = new_sheets[item.filename].encode("utf-8")
        zout.writestr(item, raw)
    zout.close()
    return out.getvalue()


def _drop_calcchain_refs(data):
    zin = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        raw = zin.read(item.filename)
        if item.filename == "[Content_Types].xml":
            raw = re.sub(rb'<Override[^>]*calcChain[^>]*/>', b"", raw)
        elif item.filename == "xl/_rels/workbook.xml.rels":
            raw = re.sub(rb'<Relationship[^>]*calcChain[^>]*/>', b"", raw)
        zout.writestr(item, raw)
    zout.close()
    return out.getvalue()


def _full_calc(raw, precision_shown=False):
    """Excel works every formula out again on opening - and, for a workbook set to "precision as displayed", the same
    way the bill was worked out here (a format kept without the setting would otherwise come back with other figures)."""
    s = raw.decode("utf-8")
    drop = r'\s(fullCalcOnLoad|calcCompleted' + (r'|fullPrecision' if precision_shown else '') + r')="[^"]*"'
    add = ' fullCalcOnLoad="1"' + (' fullPrecision="0"' if precision_shown else '')
    if "<calcPr" in s:
        s = re.sub(r"<calcPr([^>]*?)/>", lambda m: "<calcPr" + re.sub(drop, "", m.group(1)) + add + "/>", s, count=1)
    else:
        s = s.replace("</workbook>", f'<calcPr{add}/></workbook>')
    return s.encode("utf-8")


def recover_precision_shown(model):
    """A format kept before "precision as displayed" was carried over from an .xls (914 / 915 MEP IPA02, uploaded
    30 Oct 2026) has lost the setting, so its figures here are not Excel's (35,471.055 for Excel's 35,471.07).
    When every formula gives Excel's saved figure with the setting and some do not without it, the workbook was
    set that way: the model is marked (in memory - nothing stored changes) and the new check is returned."""
    if model.get("precision_shown") or not model.get("sheets"):
        return None
    now = check_against_excel(model)
    if not now.get("mismatch"):
        return None
    model["precision_shown"] = True
    chk = check_against_excel(model)
    if chk.get("mismatch") or chk["same"] <= now["same"]:
        model.pop("precision_shown", None)
        return None
    return chk


CELL = re.compile(r'<c\b([^>]*?)(/>|>(.*?)</c>)', re.S)
FORMULA = re.compile(r'<f\b[^>]*?(?:/>|>.*?</f>)', re.S)
ROW = re.compile(r'<row\b[^>]*?\br="(\d+)"[^>]*?(?:/>|>.*?</row>)', re.S)


FILE_HF = re.compile(r"&[FAZ]")       # &F file name, &A sheet name, &Z path: Excel's own in a header - not for the client


def _drop_file_hf(xml):
    """A page header or footer that prints the file / sheet name (IC/913_IPA_10.xlsx/IPA/26) is taken off;
    "Page 1 of 9" stays."""
    def fix(m):
        return "" if FILE_HF.search(m.group(2).replace("&amp;", "&")) else m.group(0)
    return re.sub(r"<((?:odd|even|first)(?:Header|Footer))>(.*?)</\1>", fix, xml, flags=re.S)


REF_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:('(?:[^']|'')+'|[A-Za-z0-9_.]+)!)?(\$?)([A-Z]{1,3})(\$?)(\d+)(?![A-Za-z0-9_(])")


def _unq(name):
    name = name or ""
    return name[1:-1].replace("''", "'") if name.startswith("'") else name


def shift_formula(f, own_sheet, target, r, n):
    """Cell refs on `target` at or below row r moved down by n - refs written in a formula on own_sheet
    (unprefixed refs mean own_sheet)."""
    def one(m):
        sheet = _unq(m.group(1)) if m.group(1) else own_sheet
        if sheet.strip().lower() != target.strip().lower():
            return m.group(0)
        row = int(m.group(5))
        if row < r:
            return m.group(0)
        pre = m.group(0)[:m.start(2) - m.start(0)]
        return f"{pre}{m.group(2)}{m.group(3)}{m.group(4)}{row + n}"
    return REF_RE.sub(one, f)


RANGE_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:('(?:[^']|'')+'|[A-Za-z0-9_.]+)!)?(\$?[A-Z]{1,3}\$?)(\d+):(\$?[A-Z]{1,3}\$?)(\d+)(?![A-Za-z0-9_(])")


def grow_ranges(f, own_sheet, target, r, n):
    """A total over the rows just above an insertion takes the new rows in: A5:A20 with rows put in at 21 -> A5:A21.
    (Only ranges of more than one row on `target` that end on row r-1.)"""
    def one(m):
        sheet = _unq(m.group(1)) if m.group(1) else own_sheet
        if sheet.strip().lower() != target.strip().lower():
            return m.group(0)
        a, b = int(m.group(3)), int(m.group(5))
        if b != r - 1 or a >= b:
            return m.group(0)
        return m.group(0)[:m.start(5) - m.start(0)] + str(b + n)
    return RANGE_RE.sub(one, f)


def _same_row_formula(f, own_sheet, row):
    """The formula's refs are all on `row` of its own sheet, relative (G13 = F13*E13, I13 = J13-H13): it can be copied
    to another line. Arithmetic with no refs at all (=52826.96/2) is a typed figure, not copied."""
    refs = list(REF_RE.finditer(f))
    if not refs:
        return False
    for m in refs:
        if m.group(1) and _unq(m.group(1)).strip().lower() != own_sheet.strip().lower():
            return False
        if m.group(4) or int(m.group(5)) != row:
            return False
    return True


def _move_row(f, frm, to):
    return REF_RE.sub(lambda m: m.group(0)[:m.start(5) - m.start(0)] + str(to) if int(m.group(5)) == frm and not m.group(4) else m.group(0), f)


def row_opts(x):
    """The options of a `_rows` entry [at, n, like, opts]: {"kind": "line"|"head", "last_c", "zero": [cols]}."""
    return x[3] if len(x) > 3 and isinstance(x[3], dict) else {}


def insert_rows(model, sheet, r, n, like=None, opts=None):
    """A new model with n rows put in before row r of `sheet`: cells below move down, every formula in the
    workbook that points at them follows, so do merges, heights, hidden rows, pictures, print area and breaks.
    The new rows take the look (borders, fonts) of the row they were put in front of."""
    import copy
    m = dict(model); m["sheets"] = []
    for s in model["sheets"]:
        s2 = dict(s)
        if s["name"] == sheet:
            cells = {}
            for k, cell in s["cells"].items():
                rr, cc = (int(x) for x in k.split(","))
                cell = dict(cell)
                if "f" in cell:
                    cell["f"] = shift_formula(cell["f"], s["name"], sheet, r, n)
                if "f" in cell and opts and opts.get("kind") == "line":
                    cell["f"] = grow_ranges(cell["f"], s["name"], sheet, r, n)
                cells[f"{rr + n if rr >= r else rr},{cc}"] = cell
            # the new rows: the ruled, empty look of the rows they are modelled on (row r unless told otherwise)
            srcs = [int(x) for x in (like or [])] or [r]
            for i in range(n):
                sr = srcs[min(i, len(srcs) - 1)]
                for cc in range(1, s["maxc"] + 1):
                    src = s["cells"].get(f"{sr},{cc}")
                    if src and src.get("s"):
                        cells[f"{r + i},{cc}"] = {"s": src["s"]}
                if opts and opts.get("kind") == "line":     # a new line: the row-by-row formulas of the line it is modelled on
                    zero = set(int(z) for z in opts.get("zero") or [])
                    for cc in range(1, int(opts.get("last_c") or s["maxc"]) + 1):
                        src = s["cells"].get(f"{sr},{cc}")
                        if not src:
                            continue
                        if "f" in src and _same_row_formula(src["f"], s["name"], sr):
                            cells[f"{r + i},{cc}"] = {"s": src.get("s"), "f": _move_row(src["f"], sr, r + i), "new": True}
                        elif cc in zero:
                            cells[f"{r + i},{cc}"] = {"s": src.get("s"), "v": 0, "new": True}
            s2["cells"] = cells
            s2["maxr"] = s["maxr"] + n
            rowh = {str(k): v for k, v in s["rowh"].items()}
            s2["rowh"] = {(str(int(k) + n) if int(k) >= r else k): v for k, v in rowh.items()}
            for i in range(n):
                sr = srcs[min(i, len(srcs) - 1)]
                if str(sr) in rowh:
                    s2["rowh"][str(r + i)] = rowh[str(sr)]
            s2["hidden_rows"] = [x + n if x >= r else x for x in s.get("hidden_rows", [])]
            s2["merges"] = [[a + n if a >= r else a, b, c2 + n if c2 >= r else c2, d] for a, b, c2, d in s.get("merges", [])]
            pa = list(s["print_area"]); pa[2] = pa[2] + n if pa[2] >= r else pa[2]; s2["print_area"] = pa
            if s.get("print"):
                pr = dict(s["print"]); pr["breaks"] = [x + n if x >= r else x for x in pr.get("breaks", [])]
                if pr.get("titles"):
                    pr["titles"] = [x + n if x >= r else x for x in pr["titles"]]
                s2["print"] = pr
            ims = []
            for im in s.get("images", []):
                im = dict(im)
                if im["r"] + 1 >= r:
                    im["r"] += n
                if "r2" in im and im["r2"] + 1 >= r:
                    im["r2"] += n
                ims.append(im)
            s2["images"] = ims
        else:
            cells = {}
            for k, cell in s["cells"].items():
                if "f" in cell and sheet.lower() in cell["f"].lower():
                    cell = dict(cell); cell["f"] = shift_formula(cell["f"], s["name"], sheet, r, n)
                    if opts and opts.get("kind") == "line":
                        cell["f"] = grow_ranges(cell["f"], s["name"], sheet, r, n)
                cells[k] = cell
            s2["cells"] = cells
        m["sheets"].append(s2)
    return m


def expand(model, inputs):
    """The format with this bill's inserted rows applied ({sheet: {"_rows": [[r, n], ...]}}); the map read again."""
    rows = [(sh, x) for sh, inp in (inputs or {}).items() for x in (inp.get("_rows") or []) if isinstance(inp, dict)]
    if not rows:
        return model
    m = model
    for sh, x in rows:
        m = insert_rows(m, sh, int(x[0]), int(x[1]), x[2] if len(x) > 2 else None, row_opts(x))
    m["map"] = find_inputs(m)
    return m


def pay_rows_like(model, inputs):
    """The lines of the previous-payments table filled on a bill whose look differs from the table's first bill line
    - a spare row of the workbook styled bigger (914 APP A: spare rows 18 pt, bill lines 16 pt), or a row put in
    like one - {sheet: {row: first bill row}}. Header, total and signature rows are outside the table."""
    out = {}
    for p in (model.get("map") or {}).get("payments", []):
        s = next((x for x in model["sheets"] if x["name"] == p["sheet"]), None)
        if not s:
            continue
        cells = s["cells"]; inp = (inputs or {}).get(p["sheet"]) or {}
        dc = p["cols"].get("desc")
        rows = range(p["head_row"] + 1, p["total_row"])
        base = next((r for r in rows if isinstance((cells.get(f"{r},{dc}") or {}).get("v"), str)
                     and re.search(r"[A-Za-z]", cells[f"{r},{dc}"]["v"]) and (cells.get(f"{r},{dc}") or {}).get("v", "").strip()), None)
        if base is None:
            continue
        bcols = {int(k.split(",")[1]): c.get("s") for k, c in cells.items() if k.split(",")[0] == str(base)}
        for r in rows:
            if r == base:
                continue
            filled = any(inp.get(f"{r},{c}") not in (None, "") or (cells.get(f"{r},{c}") or {}).get("v") not in (None, "")
                         for c in p["cols"].values())
            if filled and any((cells.get(f"{r},{c}") or {}).get("s") != sid for c, sid in bcols.items()):
                out.setdefault(p["sheet"], {})[r] = base
    return out


def restyle_pay_rows(model, inputs):
    """The bill with every filled previous-payments line drawn like the first one (font, size, alignment, number
    format, borders, row height); the 'changed this month' yellow is only a fill on top. Same object back when
    nothing differs. The pairs are kept on the copy (_restyled) for the Excel file."""
    pairs = pay_rows_like(model, inputs)
    if not pairs:
        return model
    m = dict(model)
    m["sheets"] = []
    for s in model["sheets"]:
        pr = pairs.get(s["name"])
        if not pr:
            m["sheets"].append(s); continue
        s2 = dict(s); cells = dict(s["cells"]); rowh = dict(s.get("rowh") or {})
        for r, b in pr.items():
            for k, c in s["cells"].items():
                rr, cc = k.split(",")
                if rr != str(b):
                    continue
                t = dict(cells.get(f"{r},{cc}") or {})
                t["s"] = c.get("s")
                cells[f"{r},{cc}"] = t
            if str(b) in rowh:
                rowh[str(r)] = rowh[str(b)]
        s2["cells"] = cells; s2["rowh"] = rowh
        m["sheets"].append(s2)
    m["_restyled"] = {sh: {int(r): int(b) for r, b in pr.items()} for sh, pr in pairs.items()}
    return m


def _xml_restyle_rows(xml, pairs):
    """In the sheet's XML: each row in pairs takes its model row's cell styles (s=) and height."""
    def row_of(r):
        return re.search(r'<row\b[^>]*?\br="%d"[^>]*?(?:/>|>.*?</row>)' % r, xml, re.S)
    for r, b in pairs.items():
        bm, tm = row_of(b), row_of(r)
        if not bm or not tm:
            continue
        bs = {mm.group(1): mm.group(2) for mm in re.finditer(r'<c\b[^>]*?\br="([A-Z]+)\d+"[^>]*?\bs="(\d+)"', bm.group(0))}
        def cfix(x):
            col = re.search(r'\br="([A-Z]+)\d+"', x.group(0)).group(1)
            if col not in bs:
                return x.group(0)
            a = x.group(0)
            return re.sub(r'\bs="\d+"', f's="{bs[col]}"', a, count=1) if re.search(r'\bs="\d+"', a) else a.replace("<c ", f'<c s="{bs[col]}" ', 1)
        row = re.sub(r'<c\b[^>]*?>', cfix, tm.group(0))
        bh = re.search(r'\bht="([\d.]+)"', re.match(r'<row\b[^>]*>', bm.group(0)).group(0))
        if bh:
            head = re.match(r'<row\b[^>]*>', row).group(0)
            nh = re.sub(r'\bht="[\d.]+"', f'ht="{bh.group(1)}"', head) if 'ht="' in head else head.replace("<row ", f'<row ht="{bh.group(1)}" customHeight="1" ', 1)
            row = nh + row[len(head):]
        xml = xml[:tm.start()] + row + xml[tm.end():]
    return xml


# ---------------------------------------------------------------------------------- dates: DD/MM/YYYY everywhere (7 Nov 2026)
DMY = "dd/mm/yyyy"
_MON = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def is_date_nf(nf):
    """A number format that shows a date (d-mmm-yyyy, mm/dd/yyyy, dd-mm-yy, [$-409]d-mmm-yy ...), not a figure."""
    t = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", nf or "")
    return bool(re.search(r"[dy]", t, re.I)) and not re.search(r"[0#?]", t) and "general" not in t.lower()


def dmy_nf(nf):
    """Every date shows DD/MM/YYYY (with HH:mm when the format has a time). DD-MMM-YYYY chosen by the office stays."""
    if not is_date_nf(nf):
        return nf
    if nf.strip().lower() in ("dd-mmm-yyyy", DMY):
        return nf
    t = re.sub(r'"[^"]*"|\[[^\]]*\]', "", nf)
    return DMY + (" hh:mm" if re.search(r"h", t, re.I) else "")


_TXT_DATE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-]+(?:of\s+)?(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?,?[\s\-]+(\d{4}|\d{2})\b"
    r"|\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b"
    r"|(?<![\d/.\-])(\d{1,2})([.\-])(\d{1,2})\8(\d{4})(?![\d/.\-])", re.I)


def dmy_text(t):
    """Dates written inside text as DD/MM/YYYY - only the date part: "Concrete pouring - 8th September 2026" ->
    "Concrete pouring - 08/09/2026"; 8-May-2026, May 8, 2026, 06.10.2026 the same. Day first, always."""
    if not isinstance(t, str) or not re.search(r"\d", t):
        return t
    def rep(m):
        try:
            if m.group(1):
                d, mo, y = int(m.group(1)), _MON[m.group(2)[:3].lower()], int(m.group(3))
            elif m.group(4):
                d, mo, y = int(m.group(5)), _MON[m.group(4)[:3].lower()], int(m.group(6))
            else:
                d, mo, y = int(m.group(7)), int(m.group(9)), int(m.group(10))
            y = y + 2000 if y < 100 else y
            _dt.date(y, mo, d)
            return f"{d:02d}/{mo:02d}/{y}"
        except (ValueError, KeyError):
            return m.group(0)
    return _TXT_DATE.sub(rep, t)


def dates_dmy(model):
    """The bill with every date cell shown DD/MM/YYYY and the dates written in its text the same way - the stored
    date values never change. Same object back when nothing is a date."""
    st0 = model.get("styles") or []
    newst = [dict(x, nf=dmy_nf(x.get("nf", "General"))) if is_date_nf(x.get("nf", "General")) else x for x in st0]
    txt = any(isinstance(c.get("v"), str) and dmy_text(c["v"]) != c["v"] for s in model["sheets"] for c in s["cells"].values())
    if newst == st0 and not txt:
        return model
    m = dict(model); m["styles"] = newst
    if txt:
        m["sheets"] = []
        for s in model["sheets"]:
            ch = {k: dict(c, v=dmy_text(c["v"])) for k, c in s["cells"].items() if isinstance(c.get("v"), str) and dmy_text(c["v"]) != c["v"]}
            m["sheets"].append(dict(s, cells=dict(s["cells"], **ch)) if ch else s)
    return m


def _xlsx_dates(data):
    """The Excel file with every date format DD/MM/YYYY (the dates stay real dates) and the dates written in its
    text the same way."""
    zin = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO(); zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        raw = zin.read(item.filename)
        if item.filename == "xl/styles.xml":
            x = raw.decode("utf-8")
            ids = {}
            def nfx(m):
                code = _unesc(m.group(2))
                if is_date_nf(code):
                    ids[m.group(1)] = 1
                    return m.group(0).replace(m.group(3), _esc(dmy_nf(code)))
                return m.group(0)
            x = re.sub(r'<numFmt\b[^>]*numFmtId="(\d+)"[^>]*formatCode="(([^"]*))"', nfx, x)
            # Excel's own date formats (14 = the computer's short date, 15-17 = d-mmm-yy ...): our DD/MM/YYYY instead
            if re.search(r'<xf\b[^>]*numFmtId="(1[4-7]|22)"', x):
                have = [int(i) for i in re.findall(r'<numFmt\b[^>]*numFmtId="(\d+)"', x)]
                nid = max([163] + have) + 1
                x = re.sub(r'(<xf\b[^>]*numFmtId=")(1[4-7]|22)(")', lambda m: f"{m.group(1)}{nid}{m.group(3)}", x)
                nf_el = f'<numFmt numFmtId="{nid}" formatCode="{DMY}"/>'
                if re.search(r"<numFmts\b[^>]*/>", x):
                    x = re.sub(r"<numFmts\b[^>]*/>", f'<numFmts count="1">{nf_el}</numFmts>', x, count=1)
                elif "<numFmts" in x:
                    x = re.sub(r"(<numFmts\b[^>]*>)", lambda m: m.group(1) + nf_el, x, count=1)
                    x = re.sub(r'(<numFmts\b[^>]*?\bcount=")\d+"', lambda m: f'{m.group(1)}{len(re.findall("<numFmt ", x))}"', x, count=1)
                else:
                    x = re.sub(r"(<styleSheet\b[^>]*>)", lambda m: m.group(1) + f'<numFmts count="1">{nf_el}</numFmts>', x, count=1)
            raw = x.encode("utf-8")
        elif item.filename == "xl/sharedStrings.xml" or (item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml")):
            x = raw.decode("utf-8")
            x2 = re.sub(r"(<t\b[^>]*>)(.*?)(</t>)", lambda m: m.group(1) + _esc(dmy_text(_unesc(m.group(2)))) + m.group(3), x, flags=re.S)
            if x2 != x:
                raw = x2.encode("utf-8")
        zout.writestr(item, raw)
    zout.close()
    return out.getvalue()


# ---------------------------------------------------------------------------------------- A4 on every sheet (7 Nov 2026)
A4_MARGINS = {"normal": [10, 10, 15, 15, 8, 8], "narrow": [6, 6, 12, 12, 6, 6], "wide": [20, 20, 20, 20, 10, 10]}   # mm: left right top bottom header footer
_TOTALISH = re.compile(r"\b(grand\s*total|net\s*total|sub\s*-?\s*total|total|discount|carried\s+to|collection|retention|vat|amount\s+due)\b", re.I)
_CARRIED = re.compile(r"\s*(total\s+)?(carried\s+(to|forward|over)|c\s*/\s*f\b|to\s+collection|carried\b)", re.I)
_TOTAL_LEAD = re.compile(r"\s*(grand\s*total|net\s*total|sub\s*-?\s*total|total\b|less\s+discount|discount|net\s+amount|amount\s+due|"
                         r"carried\s+to|brought\s+forward|retention|vat\b|less\b|add\b)", re.I)
_SIGNISH = re.compile(r"\b(prepared\s+by|checked\s+by|approved\s+by|certified\s+by|signature)\b", re.I)


def a4_pages(model, inputs=None):
    """Every sheet of every bill set up for A4 the same way (one place for all - new sheets and bill types get it):
    A4 paper, the consultant's orientation, margins 15 / 15 / 10 / 10 mm (header / footer 8), all columns on the page
    width (the height over as many pages as needed), centred, the header rows repeated, manual breaks kept, totals
    and the signatures never split from each other, footer: the bill left, the sheet centre, Page X of Y and the
    print date right (the consultant's own header / footer kept where he has one). The office's Page setup on the
    bill (inputs[sheet]["_ps"]) comes on top."""
    mp = model.get("map") or {}
    heads = {}
    for t in mp.get("progress", []) + mp.get("payments", []) + mp.get("fees", []):
        heads.setdefault(t["sheet"], t.get("head_row"))
    m = dict(model); m["sheets"] = []
    for s in model["sheets"]:
        pr = dict(s.get("print") or {"landscape": s.get("landscape"), "hf": {}, "breaks": [], "titles": None})
        ps = ((inputs or {}).get(s["name"]) or {}).get("_ps") or {}
        pr["paper"] = 9                                   # A4, always
        if ps.get("orient") in ("portrait", "landscape"):
            pr["landscape"] = ps["orient"] == "landscape"; pr["orient_set"] = True
        mg = ps.get("margins")
        mm = mg if isinstance(mg, list) and len(mg) == 6 else A4_MARGINS.get(mg or "normal", A4_MARGINS["normal"])
        pr["m"] = [float(x) / 25.4 for x in mm]
        sc = ps.get("scale") or "width"
        if sc == "page":
            pr.update(fit=True, fw=1, fh=1, scale=100)
        elif isinstance(sc, (int, float)) and 10 <= sc <= 400:
            pr.update(fit=False, scale=int(sc))
        else:
            pr.update(fit=True, fw=1, fh=0, scale=100)
        pr["hc"] = True
        pr["minsc"] = 0.5
        pr["fill"] = sc == "width"                        # narrow sheets use the page width
        if isinstance(ps.get("titles"), list) and len(ps["titles"]) == 2:
            pr["titles"] = [int(ps["titles"][0]), int(ps["titles"][1])] if ps["titles"][0] else None
        elif not pr.get("titles") and heads.get(s["name"]):
            h = int(heads[s["name"]])
            pr["titles"] = [h, h + 1]                     # the table's own heading rows on every page
        hf = {k: v for k, v in (pr.get("hf") or {}).items() if k.startswith("h")}   # his header stays; the footer is the app's
        hf.update(fl="&B", fc="&A", fr="Page &P of &N")
        pr["hf"] = hf
        # rows kept together: a run of totals (Total / Discount / GRAND TOTAL) and the signature block
        # (a row is a total when its first words say so - "TOTAL CARRIED TO COLLECTION", "Less Discount" -
        # never a column heading row with "Total %" or "Total Work Done" further along it)
        cells = s["cells"]
        words, first = {}, {}
        for k, c in sorted(cells.items(), key=lambda kv: tuple(int(x) for x in kv[0].split(","))):
            v = c.get("v")
            if isinstance(v, str) and v.strip() and not v.strip().startswith("="):
                r = int(k.split(",")[0]); words[r] = words.get(r, "") + " " + v
                first.setdefault(r, v.strip())
        keep, run = [], None
        for r in sorted(words):
            t = words[r]
            if _TOTAL_LEAD.match(first[r]) and len(t) < 160:
                run = [run[0], r] if run and r - run[1] <= 1 else [r, r]
                if keep and keep[-1][0] == run[0]:
                    keep[-1] = run
                else:
                    keep.append(run)
            elif _SIGNISH.search(t):
                keep.append([r, min(r + 4, s.get("maxr", r + 4))]); run = None
            else:
                run = None
        pr["keep"] = [x for x in keep if x[1] > x[0]]
        # The consultant ends each of his pages with "TOTAL CARRIED TO COLLECTION" (or "... carried forward") and
        # starts the next with its headings. Excel only gets that right at his own scale and paper; on A4 the page
        # must end there whatever the scale: a page break after every such row (not after the sheet's last row).
        last = max(words) if words else 0
        carried = [r for r in sorted(words) if r < last - 1 and _CARRIED.match(first[r])]
        if carried:
            pr["breaks"] = sorted(set(pr.get("breaks") or []) | set(carried))
            pr["carried"] = carried
        if ps.get("area") and isinstance(ps["area"], list) and len(ps["area"]) == 4:
            s = dict(s, print_area=[int(x) for x in ps["area"]])
        m["sheets"].append(dict(s, print=pr))
    return m


def remarks_cols(s, styles=None):
    return head_cols(s, styles, r"\s*remarks?\s*:?\s*")


def with_defaults(model, inputs):
    """The bill's typed cells with the office's standing look added to its formatting (7 Nov 2026): Description and
    Remarks wrap inside their cells (never cut off at the edge - the row grows) and Remarks are in the sheet's normal
    black. Whatever the office set with the toolbar wins. Used for the screen, PDF and Excel alike."""
    styles = model.get("styles") or []
    out = None
    for s in model["sheets"]:
        want = {}
        for c, (r0, r1) in head_cols(s, styles, r"\s*remarks?\s*:?\s*").items():
            for r in range(r0, r1 + 1):
                cell = s["cells"].get(f"{r},{c}") or {}
                if "f" in cell:
                    continue
                st = styles[cell.get("s", 0)] if styles else {}
                typed = ((inputs or {}).get(s["name"]) or {}).get(f"{r},{c}")
                # a remark typed on the bill wraps (Alt+Enter lines); the consultant's own keep his layout
                w = {} if st.get("wrap") or not isinstance(typed, str) or not typed.strip() else {"wrap": True}
                if (st.get("fc") or "").upper() not in ("", "000000"):
                    w["fc"] = ""
                if w:
                    want[f"{r},{c}"] = w
        # (Description is left as the consultant laid it out: wrapping it by default made the printed pages run
        # longer than his and cut rows off - 7 Nov 2026; Wrap on the toolbar does it where wanted)
        if not want:
            continue
        if out is None:
            out = dict(inputs or {})
        inp = dict(out.get(s["name"]) or {})
        f = {k: dict(w, **(inp.get("_fmt") or {}).get(k, {})) for k, w in want.items()}
        f.update({k: v for k, v in (inp.get("_fmt") or {}).items() if k not in f})
        inp["_fmt"] = f
        out[s["name"]] = inp
    return inputs if out is None else out


def head_cols(s, styles, pat):
    """A sheet's Remarks column(s): {column: (first row, last row)} - every row of the table under the "Remarks"
    heading (items, section headings, blank rows), down to the last ruled cell of that column (the signature block
    and the empty page below are not part of it)."""
    out = {}
    for k, cell in s["cells"].items():
        v = cell.get("v")
        if not isinstance(v, str) or not re.fullmatch(pat, v, re.I):
            continue
        r, c = (int(x) for x in k.split(","))
        def ruled(rr):
            x = s["cells"].get(f"{rr},{c}")
            if not x:
                return False
            if styles is None:
                return bool(x.get("s"))
            st = styles[x.get("s", 0)] if x.get("s", 0) < len(styles) else {}
            return any(st.get("bd") or [0, 0, 0, 0])
        def words(rr):
            return " ".join(str(s["cells"].get(f"{rr},{cc}", {}).get("v") or "") for cc in range(1, s.get("maxc", c) + 1))
        last, rr, gap = r, r + 1, 0
        while rr <= s.get("maxr", r) and gap < 2:
            w = words(rr)
            if re.search(r"checked\s+by|prepared\s+by|approved\s+by|signature", w, re.I):
                break                                     # the signature block is not part of the table
            if ruled(rr):
                last, gap = rr, 0
            else:
                gap += 1
            if re.search(r"carried\s+to|grand\s+total|total\s+previous|total\s+amount\s+due", w, re.I):
                break                                     # the table's own total ends it
            rr += 1
        if last > r:
            out[c] = (r + 1, last)
    return out


def is_remark(s, k, cols=None):
    cols = remarks_cols(s) if cols is None else cols
    r, c = (int(x) for x in k.split(",")[:2])
    return c in cols and cols[c][0] <= r <= cols[c][1]


FMT_KEYS = ("sz", "b", "i", "u")
ALIGNS = ("left", "center", "right", "dec")             # dec = decimal points under each other (right in Excel)
VALIGNS = ("top", "center", "bottom")
FMT_EXTRA = ("_fmt", "_rowh", "_colw", "_merge", "_brk", "_ps")   # the office's own look on a sheet, kept on the bill
BD_W = {"thin": 1, "dashed": 1, "medium": 2, "thick": 3, "double": 3}


def apply_fmt(model, inputs):
    """The bill with the office's own formatting from the Sheets step on top of the consultant's: per cell
    {"s": a style of the format to take (Match row above), "sz", "b", "i", "u"} in inputs[sheet]["_fmt"], and row
    heights in inputs[sheet]["_rowh"]. Same object back when there is none; the format is never changed."""
    todo = {sh: inp for sh, inp in (inputs or {}).items() if isinstance(inp, dict) and any(inp.get(k) for k in FMT_EXTRA)}
    if not todo:
        return model
    m = dict(model)
    styles = list(model["styles"]); m["styles"] = styles
    key = {repr(sorted(st.items())): i for i, st in enumerate(styles)}
    m["sheets"] = []
    for s in model["sheets"]:
        inp = todo.get(s["name"])
        if not inp:
            m["sheets"].append(s); continue
        s2 = dict(s); cells = dict(s["cells"]); rowh = dict(s.get("rowh") or {})
        for k, f in (inp.get("_fmt") or {}).items():
            if not isinstance(f, dict):
                continue
            cell = dict(cells.get(k) or {})
            st = dict(styles[cell.get("s", 0)])
            if isinstance(f.get("s"), int) and 0 <= f["s"] < len(styles):
                # Match row above: its font, size, bold / italic / underline, colour, alignment and borders - the
                # cell keeps its own number format and shading (990,000.00 stays 990,000.00)
                for a, x in styles[f["s"]].items():
                    if a not in ("nf", "fill"):
                        st[a] = x
            for a in FMT_KEYS:
                if a in f:
                    st[a] = (float(f[a]) if a == "sz" else (("single" if f[a] else None) if a == "u" else bool(f[a])))
            if isinstance(f.get("nf"), str) and f["nf"]:
                st["nf"] = f["nf"]                        # how a number shows - the value itself is never changed
            if f.get("ha") in ALIGNS:
                st["ha"] = f["ha"]
            if f.get("va") in VALIGNS:
                st["va"] = f["va"]
            if "ind" in f:
                st["ind"] = max(0, min(10, int(f["ind"] or 0)))
            if "wrap" in f:
                st["wrap"] = bool(f["wrap"])
            if "font" in f and f["font"]:
                st["font"] = str(f["font"])[:40]
            if "fc" in f:
                st["fc"] = str(f["fc"] or "").upper()
            if isinstance(f.get("bd"), dict):            # borders: each side "thin" / "medium" / "thick" / "dashed" / "double" / ""
                bd = list(st.get("bd") or [0, 0, 0, 0]); bds = list(st.get("bds") or [None] * 4)
                for i, side in enumerate("lrtb"):
                    if side in f["bd"]:
                        nm = f["bd"][side] or ""
                        bd[i] = BD_W.get(nm, 0); bds[i] = nm or None
                st["bd"] = bd; st["bds"] = bds
                if f.get("bdc") is not None:
                    st["bdc"] = str(f["bdc"] or "").upper()
            kk = repr(sorted(st.items()))
            if kk not in key:
                key[kk] = len(styles); styles.append(st)
            cell["s"] = key[kk]
            cells[k] = cell
        for r, h in (inp.get("_rowh") or {}).items():
            try:
                rowh[str(int(r))] = float(h)
            except (TypeError, ValueError):
                pass
        colw = dict(s.get("colw") or {})
        for c, w in (inp.get("_colw") or {}).items():
            try:
                colw[str(int(c))] = float(w)
            except (TypeError, ValueError):
                pass
        merges = [list(x) for x in s.get("merges") or []]
        for op in inp.get("_merge") or []:
            kind, box = op[0], [int(x) for x in op[1:5]]
            # anything overlapping the block comes apart first; "add" then puts the block together
            merges = [m for m in merges if m[2] < box[0] or m[0] > box[2] or m[3] < box[1] or m[1] > box[3]]
            if kind == "add" and (box[0] != box[2] or box[1] != box[3]):
                merges.append(box)
        if inp.get("_brk"):
            pr = dict(s.get("print") or {"paper": 9, "landscape": s.get("landscape"), "fit": s.get("fit"), "fw": 1, "fh": 0, "scale": 100,
                                         "m": [.7, .7, .75, .75, .3, .3], "hc": False, "vc": False, "titles": None, "breaks": [], "hf": {}})
            br = set(int(x) for x in pr.get("breaks") or [])
            br |= set(int(x) for x in inp["_brk"].get("add") or [])
            br -= set(int(x) for x in inp["_brk"].get("del") or [])
            pr["breaks"] = sorted(br)
            s2["print"] = pr
        s2["cells"] = cells; s2["rowh"] = rowh; s2["colw"] = colw; s2["merges"] = merges
        m["sheets"].append(s2)
    return m


def _fmt_shift(inp, out, fn):
    """_fmt / _rowh carried along when rows move: fn(row) -> new row, or None when the row went."""
    f = {}
    for k, v in (inp.get("_fmt") or {}).items():
        r, c = (int(x) for x in k.split(","))
        nr = fn(r)
        if nr is not None:
            f[f"{nr},{c}"] = v
    if f:
        out["_fmt"] = f
    h = {}
    for r, v in (inp.get("_rowh") or {}).items():
        nr = fn(int(r))
        if nr is not None:
            h[str(nr)] = v
    if h:
        out["_rowh"] = h
    if inp.get("_colw"):
        out["_colw"] = dict(inp["_colw"])
    mg = []
    for op in inp.get("_merge") or []:
        r1, r2 = int(op[1]), int(op[3])
        n1 = fn(r1)
        n2 = fn(r2)
        if n1 is None and n2 is None:
            continue
        if n1 is None:
            n1 = fn(r1 + 1) if fn(r1 + 1) is not None else n2
        if n2 is None:
            n2 = fn(r2 - 1) if fn(r2 - 1) is not None else n1
        # a block a row is put into grows (fn moves the rows below; the block's last row follows)
        mg.append([op[0], n1, op[2], n2, op[4]])
    if mg:
        out["_merge"] = mg
    if inp.get("_brk"):
        b = {k: [fn(int(x)) for x in v if fn(int(x)) is not None] for k, v in inp["_brk"].items()}
        out["_brk"] = b


def _held_moved(held, f):
    """Authority fees held on a bill (switch off, 19/12/2026) follow their rows when rows are put in or taken out."""
    out = []
    for h in held or []:
        r = int(h["r"])
        nr = f(r)
        if nr is None:
            continue
        cells = {}
        for k, x in (h.get("cells") or {}).items():
            c = k.split(",")[1]
            cells[f"{nr},{c}"] = x
        out.append(dict(h, r=nr, cells=cells))
    return out


def shift_inputs(inp, sheet, at, n):
    """A sheet's typed cells after n rows are put in before row `at`: keys below move down, formulas typed on the
    sheet follow, the hidden-row list too."""
    out = {}
    for k, v in (inp or {}).items():
        if k.startswith("_"):
            out[k] = v; continue
        r, c = (int(x) for x in k.split(","))
        if isinstance(v, str) and v.startswith("="):
            v = "=" + shift_formula(v[1:], sheet, sheet, at, n)
        out[f"{r + n if r >= at else r},{c}"] = v
    for hk in ("_hide", "_heads", "_blank"):
        if out.get(hk):
            out[hk] = [r + n if r >= at else r for r in out[hk]]
    if out.get("_held") is not None:
        out["_held"] = _held_moved(out["_held"], lambda r: r + n if r >= at else r)
    for k_ in FMT_EXTRA:
        out.pop(k_, None)
    _fmt_shift(inp or {}, out, lambda r: r + n if r >= at else r)
    return out


def added_rows(inputs, sheet):
    """Rows put in on the bill (or an earlier bill) as lines / headings: {row now: (index in _rows, kind)}."""
    rows = ((inputs or {}).get(sheet) or {}).get("_rows") or []
    out = {}
    for j, x in enumerate(rows):
        kind = row_opts(x).get("kind")
        if not kind:
            continue
        for i in range(int(x[1])):
            p = int(x[0]) + i
            for y in rows[j + 1:]:                       # moved down by the rows put in above it later
                if int(y[0]) <= p:
                    p += int(y[1])
            out[p] = (j, kind)
    return out


def drop_added(inputs, sheet, row):
    """A line / heading put in on the bill taken out again: the rows below move back up, every later insertion,
    typed cell and formula with them. Returns the new inputs (None if the row was not put in on the bill)."""
    inp = dict((inputs or {}).get(sheet) or {})
    rows = [list(x) for x in inp.get("_rows") or []]
    hit = added_rows(inputs, sheet).get(row)
    if not hit or int(rows[hit[0]][1]) != 1:
        return None
    j = hit[0]
    p = int(rows[j][0])                                  # where it is at each later insertion
    for y in rows[j + 1:]:
        if int(y[0]) <= p:
            p += int(y[1])
        else:
            y[0] = int(y[0]) - 1
            if len(y) > 2 and y[2]:
                y[2] = [int(z) - 1 if int(z) > p else int(z) for z in y[2]]
    del rows[j]
    out = {}
    for k, v in inp.items():
        if k.startswith("_"):
            continue
        r, c = (int(x) for x in k.split(","))
        if r == row:
            continue
        if isinstance(v, str) and v.startswith("="):
            v = "=" + shift_formula(v[1:], sheet, sheet, row + 1, -1)
        out[f"{r - 1 if r > row else r},{c}"] = v
    for hk in ("_hide", "_heads", "_blank"):
        if inp.get(hk):
            out[hk] = [r - 1 if r > row else r for r in inp[hk] if r != row]
    for k, v in inp.items():
        if k.startswith("_") and k not in ("_hide", "_heads", "_blank", "_rows") + FMT_EXTRA:
            out[k] = v
    _fmt_shift(inp, out, lambda r: None if r == row else (r - 1 if r > row else r))
    if inp.get("_held") is not None:
        out["_held"] = _held_moved(inp["_held"], lambda r: None if r == row else (r - 1 if r > row else r))
    if rows:
        out["_rows"] = rows
    res = dict(inputs); res[sheet] = out
    # formulas typed on other sheets that point below the row move back up too
    for sh, other in list(res.items()):
        if sh == sheet or sh.startswith("_") or not isinstance(other, dict):
            continue
        o2 = {}
        for k, v in other.items():
            if isinstance(v, str) and v.startswith("=") and sheet.lower() in v.lower():
                v = "=" + shift_formula(v[1:], sh, sheet, row + 1, -1)
            o2[k] = v
        res[sh] = o2
    return res


def hidden_extra(inputs, sheet):
    """Rows this bill hides (last month's lines of a table, kept in the file but not printed)."""
    inp = (inputs or {}).get(sheet) or {}
    return set(int(x) for x in (inp.get("_hide") or [])) | set(int(x) for x in (inp.get("_blank") or []))


def _xml_shift_attr(xml, r, n):
    """Row numbers in a sheet's XML moved down: <row r>, <c r>, mergeCell refs, dimension, breaks, sqref."""
    def row_fix(m):
        rr = int(m.group(2))
        return m.group(0) if rr < r else f'{m.group(1)}{rr + n}"'
    xml = re.sub(r'(<row\b[^>]*?\br=")(\d+)"', row_fix, xml)
    xml = re.sub(r'(<c\b[^>]*?\br="[A-Z]+)(\d+)"', row_fix, xml)
    def ref_fix(m):                                      # A1:B9 style refs in attributes
        return REF_RE.sub(lambda x: x.group(0) if int(x.group(5)) < r else f"{x.group(2)}{x.group(3)}{x.group(4)}{int(x.group(5)) + n}", m.group(0))
    xml = re.sub(r'(?:ref|sqref)="[^"]*"', ref_fix, xml)
    xml = re.sub(r'<brk\b[^>]*?\bid="(\d+)"', lambda m: m.group(0) if int(m.group(1)) < r else m.group(0).replace(f'id="{m.group(1)}"', f'id="{int(m.group(1)) + n}"'), xml)
    return xml


def _xml_insert_rows(xml, s_before, r, n, like=None):
    """n rows put in before row r (after the numbers below were moved down), each with the look of the row it is
    modelled on (row r unless told otherwise; `like` rows are numbered as before the move)."""
    m = re.search(r'<row\b[^>]*?\br="%d"[^>]*?(?:/>|>.*?</row>)' % (r + n), xml, re.S)
    if not m:
        return xml
    srcs = [int(x) for x in (like or [])] or [r]
    new = []
    for i in range(n):
        sr = srcs[min(i, len(srcs) - 1)]
        sr_now = sr + n if sr >= r else sr
        sm = re.search(r'<row\b[^>]*?\br="%d"[^>]*?(?:/>|>.*?</row>)' % sr_now, xml, re.S)
        row = (sm or m).group(0)
        row = re.sub(r'(<row\b[^>]*?\br=")\d+"', lambda x: f'{x.group(1)}{r + i}"', row, count=1)
        row = re.sub(r'(<c\b[^>]*?\br="[A-Z]+)\d+"', lambda x: f'{x.group(1)}{r + i}"', row)
        row = re.sub(r'\shidden="(1|true)"', "", row, count=1)
        row = CELL.sub(lambda x: "<c" + _attrs_without(x.group(1), "t") + "/>", row)        # values dropped, look kept
        new.append(row)
    return xml[:m.start()] + "".join(new) + xml[m.start():]


def _patch_sheet(raw, s, inp, vals, shown=None):
    """Text edits on the sheet's XML: only the cells that change are rewritten, nothing else is touched."""
    xml = _drop_file_hf(raw.decode("utf-8"))
    done = set()

    def one(m):
        attrs, inner = m.group(1), m.group(3) or ""
        rm = re.search(r'\br="([A-Z]+)(\d+)"', attrs)
        if not rm:
            return m.group(0)
        r, c = int(rm.group(2)), column_index_from_string(rm.group(1))
        k = f"{r},{c}"
        if k in inp and not k.startswith("_"):
            done.add(k)
            v = inp[k]
            if isinstance(v, str) and v.startswith("="):
                return _cached(attrs, f"<f>{_esc(v[1:])}</f>", vals.get(k))
            return _typed_cell(attrs, v)
        fm = FORMULA.search(inner)
        if fm and k in vals:
            return _cached(attrs, fm.group(0), vals.get(k))
        return m.group(0)

    xml = CELL.sub(one, xml)
    # a row hidden in the format that is filled in this month (a spare payments row) is shown
    filled = shown or set()
    if filled:
        def unhide(m):
            r = int(m.group(1))
            if r not in filled:
                return m.group(0)
            head_end = m.group(0).index(">")
            head = re.sub(r'\shidden="(1|true)"', "", m.group(0)[:head_end])
            return head + m.group(0)[head_end:]
        xml = ROW.sub(unhide, xml)
    hide = set(int(x) for x in (inp.get("_hide") or [])) | set(int(x) for x in (inp.get("_blank") or []))   # empty lines too
    if hide:
        def dohide(m):
            if int(m.group(1)) not in hide or 'hidden="1"' in m.group(0)[:m.group(0).index(">")]:
                return m.group(0)
            head_end = m.group(0).index(">")
            head = m.group(0)[:head_end]
            if head.endswith("/"):
                head = head[:-1] + ' hidden="1"/'
            else:
                head += ' hidden="1"'
            return head + m.group(0)[head_end:]
        xml = ROW.sub(dohide, xml)
    # typed cells that are empty in the format (no <c> there yet)
    todo = {}
    for k, v in inp.items():
        if k.startswith("_"):
            continue
        if k not in done:
            r, c = (int(x) for x in k.split(","))
            todo.setdefault(r, []).append((c, v))
    if todo:
        def add_to_row(m):
            r = int(m.group(1))
            if r not in todo:
                return m.group(0)
            row = m.group(0)
            for c, v in sorted(todo.pop(r)):
                new = _typed_cell(f' r="{get_column_letter(c)}{r}"', v)
                if row.endswith("/>"):
                    row = row[:-2] + ">" + new + "</row>"
                    continue
                # in column order
                pos = None
                for cm in CELL.finditer(row):
                    rm = re.search(r'\br="([A-Z]+)\d+"', cm.group(1))
                    if rm and column_index_from_string(rm.group(1)) > c:
                        pos = cm.start(); break
                if pos is None:
                    pos = row.rindex("</row>")
                row = row[:pos] + new + row[pos:]
            return row
        xml = ROW.sub(add_to_row, xml)
        if todo:                                        # whole rows that do not exist yet
            sd_end = xml.index("</sheetData>") if "</sheetData>" in xml else None
            for r in sorted(todo):
                cells = "".join(_typed_cell(f' r="{get_column_letter(c)}{r}"', v) for c, v in sorted(todo[r]))
                new_row = f'<row r="{r}">{cells}</row>'
                nxt = next((m for m in ROW.finditer(xml) if int(m.group(1)) > r), None)
                if nxt:
                    xml = xml[:nxt.start()] + new_row + xml[nxt.start():]
                elif "<sheetData/>" in xml:
                    xml = xml.replace("<sheetData/>", f"<sheetData>{new_row}</sheetData>")
                else:
                    i2 = xml.index("</sheetData>"); xml = xml[:i2] + new_row + xml[i2:]
    return xml.encode("utf-8")


# ---- pages added on a bill: a copy of one of the consultant's sheets ----------------------------------------------
# A bill's inputs may hold {"_pages": {"list": [{"name": "Variations 2", "from": "Variations"}]}}: each is a copy of
# the sheet named, added after the last sheet (so no sheet's print settings move), with its own typed cells and
# lines like any sheet. The next bill keeps it (roll-over copies the inputs).
PAGE_BAD = re.compile(r"[\[\]:*?/\\]")


def pages_of(inputs):
    p = (inputs or {}).get("_pages")
    return [x for x in (p.get("list") if isinstance(p, dict) else []) or [] if isinstance(x, dict) and x.get("name") and x.get("from")]


def add_pages(model, inputs):
    """The format with this bill's added pages (before its inserted rows are applied)."""
    import copy
    pages = pages_of(inputs)
    if not pages:
        return model
    m = dict(model); m["sheets"] = list(model["sheets"])
    have = {s["name"] for s in m["sheets"]}
    for pg in pages:
        src = next((s for s in model["sheets"] if s["name"] == pg["from"]), None)
        if src is None or pg["name"] in have:
            continue
        s2 = copy.deepcopy(src)
        s2["name"] = pg["name"]; s2["visible"] = True
        s2["page_of"] = src["name"]
        m["sheets"].append(s2); have.add(pg["name"])
    m["map"] = find_inputs(m)
    return m


def add_pages_xlsx(data: bytes, inputs):
    """The workbook with this bill's added pages as real sheets: each a copy of its sheet's xml (and its drawing, so
    the logo comes too), added after the last sheet, with the copy's print area."""
    pages = pages_of(inputs)
    if not pages:
        return data
    zin = zipfile.ZipFile(io.BytesIO(data))
    names = set(zin.namelist())
    paths = _sheet_paths(zin)
    wb = zin.read("xl/workbook.xml").decode("utf-8")
    rels = zin.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    ct = zin.read("[Content_Types].xml").decode("utf-8")
    extra = {}
    sheet_ids = [int(x) for x in re.findall(r'<sheet\b[^>]*\bsheetId="(\d+)"', wb)] or [0]
    n_sheets = len(re.findall(r"<sheet\b", wb))
    for k, pg in enumerate(pages):
        src = paths.get(pg["from"])
        if not src or src not in names or pg["name"] in paths:
            continue
        new = f"xl/worksheets/sheetInfPage{k + 1}.xml"
        xml = zin.read(src).decode("utf-8")
        # only the drawing goes with the copy; other links of the sheet (printer settings, comments, tables) do not
        xml = re.sub(r"<legacyDrawing(HF)?\b[^>]*/>", "", xml)
        xml = re.sub(r"<tableParts\b.*?</tableParts>|<tableParts\b[^>]*/>", "", xml, flags=re.S)
        xml = re.sub(r"<hyperlinks>.*?</hyperlinks>", "", xml, flags=re.S)
        xml = re.sub(r'(<pageSetup\b[^>]*?)\s+r:id="[^"]*"', r"\1", xml)
        xml = re.sub(r'(<sheetView\b[^>]*?)\s+tabSelected="1"', r"\1", xml)
        src_rels = f'{src.rsplit("/", 1)[0]}/_rels/{src.rsplit("/", 1)[1]}.rels'
        new_rels = []
        dm = re.search(r'<drawing\b[^>]*r:id="([^"]+)"', xml)
        if dm and src_rels in names:
            rx = zin.read(src_rels).decode("utf-8")
            t = re.search(r'<Relationship\b[^>]*Id="%s"[^>]*Target="([^"]+)"' % re.escape(dm.group(1)), rx) or \
                re.search(r'<Relationship\b[^>]*Target="([^"]+)"[^>]*Id="%s"' % re.escape(dm.group(1)), rx)
            if t:
                dsrc = _join(src.rsplit("/", 1)[0], t.group(1))
                if dsrc in names:
                    dnew = f"xl/drawings/drawingInfPage{k + 1}.xml"
                    extra[dnew] = zin.read(dsrc)
                    drels = f'xl/drawings/_rels/{dsrc.rsplit("/", 1)[1]}.rels'
                    if drels in names:
                        extra[f"xl/drawings/_rels/drawingInfPage{k + 1}.xml.rels"] = zin.read(drels)
                    new_rels.append(f'<Relationship Id="{dm.group(1)}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawingInfPage{k + 1}.xml"/>')
                    if f'PartName="/{dnew}"' not in ct:
                        ct = ct.replace("</Types>", f'<Override PartName="/{dnew}" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/></Types>')
        if not new_rels:
            xml = re.sub(r"<drawing\b[^>]*/>", "", xml)
        else:
            extra[f"xl/worksheets/_rels/sheetInfPage{k + 1}.xml.rels"] = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                + "".join(new_rels) + "</Relationships>").encode("utf-8")
        extra[new] = xml.encode("utf-8")
        rid = f"rIdInfPage{k + 1}"
        sid = max(sheet_ids) + 1; sheet_ids.append(sid)
        wb = wb.replace("</sheets>", f'<sheet xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" name="{_esc(pg["name"])}" sheetId="{sid}" r:id="{rid}"/></sheets>', 1)
        rels = rels.replace("</Relationships>", f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheetInfPage{k + 1}.xml"/></Relationships>')
        ct = ct.replace("</Types>", f'<Override PartName="/{new}" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
        # the copy prints the same part of the page as its sheet
        src_idx = next((i for i, (nm, _p) in enumerate(paths.items()) if nm == pg["from"]), None)
        pa = re.search(r'<definedName\b[^>]*name="_xlnm\.Print_Area"[^>]*localSheetId="%s"[^>]*>([^<]*)</definedName>' % src_idx, wb) if src_idx is not None else None
        if pa:
            ref = re.sub(r"^'?[^'!]+'?!", "", _unesc(pa.group(1)).split(",")[0])
            dn = f'<definedName name="_xlnm.Print_Area" localSheetId="{n_sheets}">{_esc(chr(39) + pg["name"].replace(chr(39), chr(39) * 2) + chr(39) + "!" + ref)}</definedName>'
            wb = wb.replace("</definedNames>", dn + "</definedNames>", 1) if "</definedNames>" in wb else wb.replace("</sheets>", "</sheets><definedNames>" + dn + "</definedNames>", 1)
        n_sheets += 1
    out = io.BytesIO()
    zout = zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED)
    for item in zin.infolist():
        raw = zin.read(item.filename)
        if item.filename == "xl/workbook.xml":
            raw = wb.encode("utf-8")
        elif item.filename == "xl/_rels/workbook.xml.rels":
            raw = rels.encode("utf-8")
        elif item.filename == "[Content_Types].xml":
            raw = ct.encode("utf-8")
        zout.writestr(item, raw)
    for k, v in extra.items():
        zout.writestr(k, v)
    zout.close()
    return out.getvalue()


# ---- Sl No of the previous payments, always worked out (28/11/2026) -------------------------------------------
# A line put in (Payment Application No 10 on row 20) had no Sl No. Now the app numbers the column itself on every
# save - typed, added by the app at roll-over, removed or moved: a payment line (words in the description AND
# something in the amount) gets the next number from 1; a heading or blank line ("Previous Payments", no amount)
# gets none and the count carries on past it; the total row and everything under it is never touched.

_SN_HEAD = re.compile(r"^\s*(s\.?\s*l\.?|s\.?\s*n\.?|s\.?\s*r\.?|sr|sl|sn|no\.?|#)\s*(no\.?)?\s*$", re.I)


def pay_sn_col(model, p):
    """The Sl No column of a previous-payments table: a column left of the description headed Sl No / S.No / Sr /
    No, or else the first column when it holds numbers on the table's lines. None when there is none."""
    s = next((x for x in model["sheets"] if x["name"] == p["sheet"]), None)
    dc = p["cols"].get("desc")
    if not s or not dc or dc <= 1:
        return None
    for r in (p["head_row"], p["head_row"] + 1, p["head_row"] - 1):
        for c in range(1, dc):
            t = _text(s, r, c)
            if t and _SN_HEAD.match(t):
                return c
    nums = 0
    for r in range(p["head_row"] + 1, p["total_row"]):
        x = s["cells"].get(f"{r},1") or {}
        if isinstance(x.get("v"), (int, float)) and not isinstance(x.get("v"), bool) or ("f" in x and re.fullmatch(r"\s*\$?A\$?\d+\s*\+\s*1\s*", x["f"] or "")):
            nums += 1
    return 1 if nums else None


def with_pay_numbers(model, inputs):
    """The inputs with the Sl No of every previous-payments table worked out (see above). The inputs are returned
    as they were when nothing changes; otherwise a copy."""
    out = None
    for p in (model.get("map") or {}).get("payments", []):
        sn = pay_sn_col(model, p)
        dc, ac = p["cols"].get("desc"), p["cols"].get("amount")
        if not (sn and dc and ac) or sn in p["cols"].values():
            continue
        s = next((x for x in model["sheets"] if x["name"] == p["sheet"]), None)
        inp = (inputs or {}).get(p["sheet"]) or {}
        def cell(r, c):
            k = f"{r},{c}"
            if k in inp:
                return inp[k]
            x = s["cells"].get(k) or {}
            return x["v"] if "v" in x else (("=" + x["f"]) if x.get("f") else None)
        n = 0
        for r in range(p["head_row"] + 1, p["total_row"]):
            d, a = cell(r, dc), cell(r, ac)
            pay = isinstance(d, str) and bool(re.search(r"[A-Za-z]", d)) and a not in (None, "") and not (isinstance(a, str) and not a.strip())
            want = None
            if pay:
                n += 1
                want = n
            have = cell(r, sn)
            if pay and isinstance(have, (int, float)) and not isinstance(have, bool) and float(have) == n and f"{r},{sn}" not in inp:
                continue                                   # the workbook's own number is already right
            if not pay and have in (None, ""):
                continue
            if pay and inp.get(f"{r},{sn}") == want:
                continue
            if out is None:
                out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (inputs or {}).items()}
            out.setdefault(p["sheet"], {})[f"{r},{sn}"] = want if pay else ""
    return inputs if out is None else out


# ---- empty lines never printed; authority-fee SN per bill (28/11/2026) ------------------------------------------
# Reported: the x on an Authority fees line only blanked it, and the blank rows (the format's spare rows above the
# sub-total, and the empty line the app puts in for each new bill) still printed on APP B between the lines and
# "Sub - Total from Current Bill". Now: a line with nothing in it (description, reference, amount - or, on the
# previous-payments table, every column) is left out of every sheet, the PDF and the Excel file; so is a fee
# heading ("IPA 10") with no line under it. The SN of the fees is the app's: 1, 2, 3 under each heading.
# a heading names a bill with a number in it ("IPA 10", "IPA IPA 09" as the roll-over writes it when the bill number
# cell reads "IPA 09", "Interim Payment Application 11") or reads "This bill"; "Bill of entry - customs" is a line
def fee_total_label(d):
    """A row of a fees table that is a total of its own ("Sub-Total claimed in Previous Bills", 909 APP C row 10):
    never a fee line - not numbered, not typed over, not moved, not counted (04/12/2026)."""
    return isinstance(d, str) and bool(re.search(r"\btotal\b", d, re.I))


FEE_HEAD_RE = re.compile(r"^\s*(?:from\s+(?:the\s+)?(?:current|this|previous)\s+bill\b|this\s+bill\b|(?!bill\s+of\b)(?:ipa|bill|interim|payment\s+(?:application|certificate))\b(?=.*\d))", re.I)


def _eff(s, inp, r, c):
    """A cell as the bill has it: typed on the bill, else the format's value or formula."""
    k = f"{r},{c}"
    if k in inp:
        return inp[k]
    x = s["cells"].get(k) or {}
    return x["v"] if "v" in x else (("=" + x["f"]) if x.get("f") else None)


def _empty(v):
    return v is None or (isinstance(v, str) and not v.strip())


def _zero_formula(v):
    """An amount typed as "=0": nothing on the line."""
    return isinstance(v, str) and bool(re.fullmatch(r"\s*=\s*0+(\.0+)?\s*", v))


def fee_rows(model, inputs, t):
    """The rows of a fees table this bill shows (not hidden in the format or on the bill), each
    (row, kind): "head" (a bill's heading, no amount), "line" (something typed) or "blank"."""
    s = next((x for x in model["sheets"] if x["name"] == t["sheet"]), None)
    if not s:
        return []
    inp = (inputs or {}).get(t["sheet"]) or {}
    hid = set(s.get("hidden_rows") or []) | set(int(x) for x in inp.get("_hide") or [])
    cols = t["cols"]
    out = []
    for r in range(t["head_row"] + 1, t["total_row"]):
        if r in hid:
            continue
        d, ref, a = (_eff(s, inp, r, cols[k]) if cols.get(k) else None for k in ("desc", "ref", "amount"))
        if fee_total_label(d):
            out.append((r, "total"))
        elif _empty(d) and _empty(ref) and (_empty(a) or _zero_formula(a)):
            out.append((r, "blank"))
        elif isinstance(d, str) and FEE_HEAD_RE.match(d) and _empty(ref) and (_empty(a) or a == 0):
            out.append((r, "head"))
        else:
            out.append((r, "line"))
    return out


def blank_rows(model, inputs):
    """{sheet: [rows]} left out of the printed bill: empty lines of the fees and previous-payments tables, and a
    fee heading with no line under it."""
    out = {}
    for t in (model.get("map") or {}).get("fees", []):
        rows = fee_rows(model, inputs, t)
        drop = [r for r, k in rows if k == "blank"]
        for i, (r, k) in enumerate(rows):
            if k != "head":
                continue
            nxt = next((kk for _, kk in rows[i + 1:] if kk != "blank"), None)
            if nxt != "line":                                 # the next thing under it is another heading, or the total
                drop.append(r)
        if drop:
            out.setdefault(t["sheet"], set()).update(drop)
    for p in (model.get("map") or {}).get("payments", []):
        s = next((x for x in model["sheets"] if x["name"] == p["sheet"]), None)
        if not s:
            continue
        inp = (inputs or {}).get(p["sheet"]) or {}
        hid = set(s.get("hidden_rows") or []) | set(int(x) for x in inp.get("_hide") or [])
        sn = pay_sn_col(model, p)
        cols = [c for c in p["cols"].values() if c]
        if not cols:
            continue
        lo, hi = min(cols + ([sn] if sn else [])), max(cols + [int(s.get("maxc") or 0)])   # a remark right of the amount counts
        for r in range(p["head_row"] + 1, p["total_row"]):
            if r in hid:
                continue
            # every cell of the line empty (an SN worked out by the app does not count)
            if all(_empty(_eff(s, inp, r, c)) or c == sn for c in range(lo, hi + 1)):
                out.setdefault(p["sheet"], set()).add(r)
    return {k: sorted(v) for k, v in out.items()}


def with_fee_numbers(model, inputs):
    """The SN of the authority fees worked out: 1, 2, 3 for the lines under each heading; a heading or empty line
    has none. Rows hidden on the bill (earlier bills' lines) keep what they had. Returns a copy when anything changes."""
    out = None
    for t in (model.get("map") or {}).get("fees", []):
        sn = t["cols"].get("sn")
        if not sn:
            continue
        s = next((x for x in model["sheets"] if x["name"] == t["sheet"]), None)
        inp = (inputs or {}).get(t["sheet"]) or {}
        n = 0
        for r, k in fee_rows(model, inputs, t):
            if k == "head":
                n = 0
            want = None
            if k == "line":
                n += 1
                want = n
            have = _eff(s, inp, r, sn)
            if want is not None and isinstance(have, (int, float)) and not isinstance(have, bool) and float(have) == want:
                continue
            if want is None and _empty(have):
                continue
            if out is None:
                out = {kk: (dict(v) if isinstance(v, dict) else v) for kk, v in (inputs or {}).items()}
            out.setdefault(t["sheet"], {})[f"{r},{sn}"] = want if want is not None else ""
    return inputs if out is None else out


def fee_bill_rows(model, inputs, t):
    """The rows of this bill's part of a fees table: from its heading ("IPA 10", "From Current Bill (IPA No 10)")
    on - or every shown row when there is none - down to the row above the total. [(row, kind)]."""
    rows = fee_rows(model, inputs, t)
    last = max((i for i, (_, k) in enumerate(rows) if k == "head"), default=None)
    return rows[last:] if last is not None else rows


def with_fee_totals(model, inputs):
    """The fees' "Sub-Total from Current Bill" counts every line of this bill (04/12/2026, 909 bill 10: =SUM(D28)
    would leave a second line out): when it does not come to this bill's lines, it becomes =SUM(first:last row)
    of this bill's part. Lines of earlier bills (hidden, above the heading) stay out. Returns a copy if changed."""
    out = None
    for t in (model.get("map") or {}).get("fees", []):
        rows = fee_bill_rows(model, inputs, t)
        # no row of this bill shown at all (its heading and empty lines hidden - 913 Bill 12 with no fee of its own):
        # its part is still everything below the earlier bills' lines, and the sub-total counts nothing of theirs
        book = Book(model, inputs if out is None else out)
        ac = t["cols"]["amount"]
        num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
        want = round(sum(num(book.value(t["sheet"], r, ac)) for r, k in rows if k == "line"), 2)
        have = book.value(t["sheet"], t["total_row"], ac)
        if isinstance(have, (int, float)) and abs(have - want) < 0.005:
            continue
        s_ = next(x for x in model["sheets"] if x["name"] == t["sheet"])
        inp_ = ((inputs if out is None else out) or {}).get(t["sheet"]) or {}
        hid = set(s_.get("hidden_rows") or []) | set(int(x) for x in inp_.get("_hide") or [])
        # earlier bills' lines kept hidden in the table: this bill's sum starts below the last of them
        old = [r for r in range(t["head_row"] + 1, t["total_row"]) if r in hid and not _empty(_eff(s_, inp_, r, ac))]
        if not rows and not old:
            continue
        start = max(([rows[0][0]] if rows else []) + [r + 1 for r in old])
        if any(r < start for r, k in rows if k == "line"):
            continue                                     # a line of this bill above an earlier one: not one range - left as it is
        f = _eff(s_, inp_, t["total_row"], ac)
        m = re.fullmatch(r"\s*=\s*SUM\(\s*\$?[A-Z]{1,3}\$?(\d+)\s*(?::\s*\$?[A-Z]{1,3}\$?(\d+))?\s*\)\s*", str(f or ""), re.I)
        if not m:
            continue                                     # not a plain sum: the consultant's own - left as it is
        lab = " ".join(str(_eff(s_, inp_, t["total_row"], c) or "") for c in range(1, ac))
        if int(m.group(1)) < start and not re.search(r"current|this\s+bill|present", lab, re.I):
            continue                                     # a sum that reaches above this bill on purpose - left as it is
        # "Sub - Total from Current Bill" = SUM(D38:D46) left from the uploaded file (913 Bill 12, 19/12/2026): it took
        # in IPA 09's and IPA 11's fees again - it counts this bill's part only
        col = get_column_letter(ac)
        if out is None:
            out = {kk: (dict(v) if isinstance(v, dict) else v) for kk, v in (inputs or {}).items()}
        out.setdefault(t["sheet"], {})[f"{t['total_row']},{ac}"] = f"=SUM({col}{start}:{col}{t['total_row'] - 1})" if start < t["total_row"] else 0
    return inputs if out is None else out


def with_blanks(model, inputs):
    """The inputs with each sheet's "_blank" (rows left out of the print, see blank_rows) worked out afresh."""
    want = blank_rows(model, inputs)
    have = {sh: v.get("_blank") for sh, v in (inputs or {}).items() if isinstance(v, dict) and v.get("_blank")}
    if want == have:
        return inputs
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (inputs or {}).items()}
    for sh, v in out.items():
        if isinstance(v, dict):
            v.pop("_blank", None)
    for sh, rows in want.items():
        out.setdefault(sh, {})["_blank"] = rows
    return out


# ---- "Revised Contract Value" off the first page (30/11/2026) -------------------------------------------------
# Asked: the boxed "Revised Contract Value .... AED" row comes off page 1 (IPA) of every project's bill, with the
# empty row after it, so "Payment Summary" sits one usual gap under "Interim Bill No / Issue Date". The row stays in
# the workbook (hidden), so the contract value is still worked out and used wherever a sheet needs it. Put on new
# bills and bills still being made only - a bill sent for approval or signed prints exactly as it went out.
RCV_RE = re.compile(r"^\s*revised\s+contract\s+(value|sum|amount)\s*:?\s*$", re.I)


def contract_value_rows(model, inputs=None):
    """{sheet: [rows]} to leave out of page 1: the "Revised Contract Value" row and, when it sits between two empty
    rows, the empty row under it (two gaps would be left otherwise)."""
    s = model["sheets"][0] if model.get("sheets") else None
    if not s:
        return {}
    inp = (inputs or {}).get(s["name"]) or {}
    rows = {}
    for k, x in s["cells"].items():
        r, c = (int(v) for v in k.split(","))
        v = inp.get(k, x.get("v"))
        if v not in (None, "") or x.get("f"):
            rows.setdefault(r, []).append((c, v))
    out = []
    for r, cells in rows.items():
        if any(isinstance(v, str) and RCV_RE.match(v) for _, v in cells):
            out.append(r)
            if (r - 1) not in rows and (r + 1) not in rows and (r + 2) in rows:
                out.append(r + 1)
    return {s["name"]: sorted(out)} if out else {}


def without_contract_value(model, inputs):
    """The inputs with the "Revised Contract Value" rows of page 1 hidden (kept in the file). Returns a copy when
    anything changes."""
    want = contract_value_rows(model, inputs)
    out = inputs
    for sh, rows in want.items():
        have = set(int(x) for x in ((inputs or {}).get(sh) or {}).get("_hide") or [])
        if set(rows) <= have:
            continue
        if out is inputs:
            out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (inputs or {}).items()}
        out.setdefault(sh, {})["_hide"] = sorted(have | set(rows))
    return out


# ---- previous payments marked Pending (10 Nov 2026) ------------------------------------------------------------
# A bill submitted but not paid yet: its Received on reads "Pending". Its amount stays on the line but is left out of
# the total of previous payments - the total's SUM(E7:E22) becomes SUMIF(D7:D22,"<>Pending",E7:E22) (a single cell
# E9: IF(D9="Pending",0,E9)), on screen, in the PDF and as the formula in the Excel file.

def is_pending(v):
    return isinstance(v, str) and v.strip().lower() == "pending"


def pending_rows(model, inputs):
    """{sheet: [rows]} of the previous-payments tables whose Received on is Pending."""
    out = {}
    for p in (model.get("map") or {}).get("payments", []):
        rc = p["cols"].get("received")
        if not rc:
            continue
        s = next((x for x in model["sheets"] if x["name"] == p["sheet"]), None)
        if not s:
            continue
        inp = (inputs or {}).get(p["sheet"]) or {}
        for r in range(p["head_row"] + 1, p["total_row"]):
            k = f"{r},{rc}"
            v = inp[k] if k in inp else (s["cells"].get(k) or {}).get("v")
            if is_pending(v):
                out.setdefault(p["sheet"], []).append(r)
    return out


_UNQ_REF = re.compile(r"(?<![A-Za-z0-9_.!$'\"])(\$?)([A-Z]{1,3})(\$?)(\d+)(?::(\$?)([A-Z]{1,3})(\$?)(\d+))?(?![A-Za-z0-9_(!])")


def pending_formula(f, amt_c, rec_c, lo, hi):
    """The total's formula with the amount column's refs (rows lo..hi) leaving Pending rows out."""
    al, rl = get_column_letter(amt_c), get_column_letter(rec_c)
    parts = re.split(r'("(?:[^"]|"")*")', f)           # text in quotes is left alone
    def one(m):
        if column_index_from_string(m.group(2)) != amt_c:
            return m.group(0)
        a = int(m.group(4))
        if m.group(6):
            if column_index_from_string(m.group(6)) != amt_c:
                return m.group(0)
            b = int(m.group(8))
            if b < lo or a > hi:
                return m.group(0)
            return f'SUMIF({m.group(1)}{rl}{m.group(3)}{a}:{m.group(5)}{rl}{m.group(7)}{b},"<>Pending",{m.group(0)})'
        if not (lo <= a <= hi):
            return m.group(0)
        return f'IF({rl}{a}="Pending",0,{m.group(0)})'
    return "".join(x if i % 2 else _UNQ_REF.sub(one, x) for i, x in enumerate(parts))


def pending_totals(model, inputs):
    """The model with each previous-payments total leaving its Pending rows out (unchanged when none is Pending)."""
    pend = pending_rows(model, inputs)
    if not pend:
        return model
    m = dict(model); sheets = []
    for s in model["sheets"]:
        tabs = [p for p in (model.get("map") or {}).get("payments", []) if p["sheet"] == s["name"] and pend.get(s["name"])]
        if tabs:
            s = dict(s); s["cells"] = dict(s["cells"])
            for p in tabs:
                k = f"{p['total_row']},{p['cols']['amount']}"
                cell = s["cells"].get(k)
                if cell and "f" in cell:
                    cell = dict(cell); cell["f"] = pending_formula(cell["f"], p["cols"]["amount"], p["cols"]["received"], p["head_row"] + 1, p["total_row"] - 1)
                    cell.pop("x", None)
                    s["cells"][k] = cell
        sheets.append(s)
    m["sheets"] = sheets
    return m
