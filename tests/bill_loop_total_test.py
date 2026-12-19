"""A bill's total never takes the figure saved in the uploaded Excel just because it waits on a numbering loop (19/12/2026).

Reported: 913 Interim Bill 12 (Draft) showed TOTAL DUE 989,148.00 - the total of the Excel the format was made from
(Bill 9) - while its own lines added up to 187,745. The cover's =ROUND(SUM(E15:E21),0) was being worked out while a
cell further down the chain reached itself (a Sl No =MAX($A$5:A11)+1). Excel keeps the saved figures for the cells
IN such a loop; the app kept them for every cell waiting on it as well, the total included. Which cells were waiting
depended on the order the cells happened to be worked out in, so it could change from one restart to the next.
    python3 tests/run_all.py bill_loop_total
"""
import os, sys
sys.path.insert(0, os.getcwd())
import est_bills_engine as BE

FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  {x}"))
    if not ok:
        FAIL.append(n)


def model():
    ipa = {"name": "IPA", "visible": True, "maxr": 23, "maxc": 5, "cells": {
        "15,5": {"f": "'APP A'!E30", "x": 5000000},                     # work done to date (saved: Bill 9's figure)
        "16,5": {"f": "-'APP A'!E27", "x": -4000000},                   # less previous payments
        "17,5": {"f": "SUM(E15:E16)*0.05", "x": 50000},
        "18,5": {"v": 280},
        "22,5": {"f": "ROUND(SUM(E15:E21),0)", "x": 989148},           # what the uploaded Excel had
    }}
    appa = {"name": "APP A", "visible": True, "maxr": 30, "maxc": 5, "cells": {
        "11,1": {"f": "MAX($A$5:A11)+1", "x": 1},                       # Sl No reaching itself
        "12,1": {"f": "MAX($A$5:A12)+1", "x": 2},
        "11,5": {"f": "IF(A11>0,941779.05,0)", "x": 941779.05},
        "12,5": {"f": "IF(A12>0,467443.81,0)", "x": 467443.81},
        "27,5": {"f": "SUM(E11:E26)", "x": 941779.05},
        "30,5": {"v": 1600000},
    }}
    return {"sheets": [ipa, appa], "styles": [{}]}


def want(m, inputs=None):
    v = BE.calculate(m, inputs or {})
    work = v["APP A"]["30,5"]
    prev = v["APP A"]["27,5"]
    net = work - prev
    return v, round(net + net * 0.05 + 280, 0)


m = model()
# the total worked out first (the order that went wrong on the live server)
b = BE.Book(m, {})
t = b.value("IPA", 22, 5)
ck("total worked out first is not the saved Excel figure", t != 989148, t)
ck("total worked out first = its own lines", t == round(sum(x for x in (b.value("IPA", r, 5) for r in range(15, 22)) if isinstance(x, (int, float))), 0), t)
# the loop's own cells still keep the saved figures (as Excel does)
ck("Sl No in the loop keeps its saved figure", b.value("APP A", 11, 1) == 1.0, b.value("APP A", 11, 1))

# every order gives the same figures
v1, exp = want(m)
ck("total = work - previous + 5% + fees", v1["IPA"]["22,5"] == exp, (v1["IPA"]["22,5"], exp))
for first in (("IPA", 22, 5), ("IPA", 15, 5), ("APP A", 27, 5), ("APP A", 11, 1), ("APP A", 12, 5)):
    bb = BE.Book(m, {})
    bb.value(*first)
    ck(f"same total when {first} is worked out first", bb.value("IPA", 22, 5) == v1["IPA"]["22,5"], (first, bb.value("IPA", 22, 5)))

# more work done raises the total by that amount + 5%
v2 = BE.calculate(m, {"APP A": {"30,5": 1600000 + 26901.30}})
ck("new progress raises the total", v2["IPA"]["22,5"] == round(v1["IPA"]["22,5"] + 26901.30 * 1.05, 0), (v1["IPA"]["22,5"], v2["IPA"]["22,5"]))

print(f"\n{len(FAIL)} failed" if FAIL else "\nall passed")
sys.exit(1 if FAIL else 0)
