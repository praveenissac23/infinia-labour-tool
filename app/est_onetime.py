"""One-time data fixes that run by themselves when the app starts (after `git pull` + restart) - so a fix reaches the
live data with the normal deploy, without a separate command on the server. Each runs once (a Setting marks it done)
and only when every one of its checks passes; otherwise it writes nothing, says why in the log, and tries again at
the next start.
"""
import importlib.util
import json
import os

import models

HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.join(HERE, "..", "deploy")


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(DEPLOY, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _note(db, text):
    """Why a fix did not go in, kept in the audit log (read from the app's data, not only the server log); once a day."""
    try:
        import datetime as dt
        last = db.query(models.AuditLog).filter(models.AuditLog.action == "est_onetime").order_by(models.AuditLog.id.desc()).first()
        if last and last.details == text[:2000] and last.created_at and (dt.datetime.now(last.created_at.tzinfo) - last.created_at).days < 1:
            return
        db.add(models.AuditLog(action="est_onetime", details=text[:2000]))
        db.commit()
    except Exception:
        db.rollback()


def raida_groups(SessionLocal):
    """914 / 915 Al Raida: the items priced together as one lump sum put under their group (5 Nov 2026) - the same work
    and the same checks as deploy/sub_raida_groups_2026_11_05.py: every certificate's work to date, every bill's
    total and every line's certified figure must stay exactly as they are, or nothing is written."""
    key = "est_onetime_raida_groups_20261105"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import estimation as E
        import est_pcsheet as S
        found = [x for x in db.query(E.EstSub).filter(E.EstSub.name.ilike("%AL RAIDA%")).all()
                 if (db.get(E.EstProject, x.project_id).code or "") in ("914", "915")]
        if len(found) != 2:
            return                                   # not this database (a test copy): nothing to do
        mod = _load("sub_raida_groups_2026_11_05")
        try:
            for code, jf in mod.FILES:
                mod.one(db, E, S, code, json.load(open(os.path.join(DEPLOY, jf))), True)
        except SystemExit as e:                      # a check did not pass: nothing written, tried again next start
            db.rollback()
            print(f"Al Raida groups not put in: {e}")
            _note(db, f"Al Raida 914/915 groups NOT put in (nothing changed): {e}")
            return
        db.add(models.Setting(key=key, value="1"))
        db.add(models.AuditLog(action="est_onetime", details="Al Raida 914/915: items priced together put under their groups; "
                                                              "every certificate's figures checked unchanged"))
        db.commit()
        print("Al Raida 914 / 915: items priced together put under their groups (certificates unchanged)")
    except Exception as e:
        db.rollback()
        print("Al Raida groups:", e)
        _note(db, f"Al Raida 914/915 groups NOT put in (nothing changed): {type(e).__name__}: {e}")
    finally:
        db.close()


def abaad_whole(SessionLocal):
    """913 Al Abaad (post-tension): the schedule held one line of 21,000 - "Ground Floor Work Progress - 30% of the
    Work" - against a 70,000 subcontract, so nothing past that stage could ever be certified (6 Nov 2026, Praveen:
    21,000 is 30% of the 70,000). The line becomes the whole subcontract, 70,000, certified by %: PC-02's 100% of
    21,000 becomes 30% of 70,000 - the same 21,000. Every certificate's work to date, retention and advance recovery
    are checked unchanged, or nothing is written."""
    key = "est_onetime_abaad_whole_20261106"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import estimation as E
        import est_pcsheet as S
        subs = [x for x in db.query(E.EstSub).filter(E.EstSub.name.ilike("%AL ABAAD%")).all()
                if (db.get(E.EstProject, x.project_id).code or "") == "913"]
        if len(subs) != 1:
            return                                   # not this database (a test copy): nothing to do
        sub = subs[0]
        items = db.query(S.EstSubItem).filter(S.EstSubItem.sub_id == sub.id, S.EstSubItem.is_var == False).all()  # noqa: E712
        why = None
        if abs((sub.value or 0) - 70000) > 0.01:
            why = f"subcontract value is {sub.value:,.2f}, not 70,000"
        elif len(items) != 1 or abs((items[0].amount or 0) - 21000) > 0.01:
            why = "the schedule is no longer the one 21,000 line"
        if why:
            _note(db, f"913 Al Abaad schedule NOT changed (nothing changed): {why}")
            db.add(models.Setting(key=key, value="skipped"))
            db.commit()
            return
        it = items[0]
        pcs = db.query(E.EstSubPC).filter(E.EstSubPC.sub_id == sub.id).all()
        before = {p.id: (round(p.work_cum or 0, 2), round(p.ret_cum or 0, 2), round(p.adv_rec_cum or 0, 2)) for p in pcs}
        lines = db.query(S.EstPCLine).filter(S.EstPCLine.item_id == it.id).all()
        was = {ln.id: S.line_amount(it, ln) for ln in lines}
        for ln in lines:                                 # the same money, as a % of the whole 70,000
            if it.measure == "qty":
                worth = S.line_amount(it, ln) + (ln.deduct or 0)
                ln.qty, ln.pct = 0, 0
            else:
                worth = (it.amount or 0) * (ln.pct or 0) / 100.0
            ln.pct = round(worth / 70000 * 100, 6)
        it.measure = "pct"
        it.qty, it.unit, it.rate, it.amount = 1, it.unit or "LS", 70000.0, 70000.0
        it.description = "Post-tension works - the whole subcontract, certified by % done (Ground floor = 30%)"
        db.flush()
        for ln in lines:
            if abs(S.line_amount(it, ln) - was[ln.id]) > 0.005:
                raise SystemExit(f"a certificate line would change ({was[ln.id]:,.2f} -> {S.line_amount(it, ln):,.2f})")
        S.refresh_sub(db, sub.id)
        db.flush()
        db.expire_all()
        after = {p.id: (round(db.get(E.EstSubPC, p.id).work_cum or 0, 2), round(db.get(E.EstSubPC, p.id).ret_cum or 0, 2),
                        round(db.get(E.EstSubPC, p.id).adv_rec_cum or 0, 2)) for p in pcs}
        if after != before:
            raise SystemExit(f"certificate figures would change {before} -> {after}")
        db.add(models.Setting(key=key, value="1"))
        db.add(models.AuditLog(action="est_onetime", details="913 Al Abaad: schedule line made the whole 70,000 subcontract "
                                                              "(certified by %); every certificate's figures checked unchanged"))
        db.commit()
        print("913 Al Abaad: schedule is now the whole 70,000 (certificates unchanged)")
    except SystemExit as e:
        db.rollback()
        _note(db, f"913 Al Abaad schedule NOT changed (nothing changed): {e}")
    except Exception as e:
        db.rollback()
        _note(db, f"913 Al Abaad schedule NOT changed (nothing changed): {type(e).__name__}: {e}")
    finally:
        db.close()


def bill_signers(SessionLocal):
    """Every Draft bill nobody has signed yet: the 'Prepared, checked and approved by' lines as on 914 Interim Bill 8
    (9 Nov 2026) - names in full from each line's list (914: Anoop S -> Anoop Subramanian), 913 Interim Bill 10:
    Prepared by left for a QS to be picked, Checked by Remya Uchambally taken off, Approved by Anoop Subramanian and
    the consultant added. Bills approved or signed are not touched. Each bill's change is written to the audit log."""
    key = "est_onetime_bill_signers_20261109"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import est_bills as EB
        notes = []
        for b in db.query(EB.EstBill).filter(EB.EstBill.status == "Draft").all():
            if any((v or {}).get("signed_at") for v in EB._signs(b).values()):
                continue
            fmt = db.get(EB.EstBillFormat, b.format_id)
            if not fmt:
                continue
            try:
                inputs = json.loads(json.dumps(EB._inputs(b)))
                model = EB._bill_model(fmt, inputs)
                values = EB.BE.calculate(model, inputs)
                cons = ((EB._cover(model, values) or {}).get("facts") or {}).get("consultant") or ""
                due0 = b.total_due
                EB._undo_skip()
                log = EB.apply_roles(b, model, inputs, cons)
                inputs, values = EB._calc(model, inputs)
                b.inputs = json.dumps(inputs)
                EB._save_totals(b, model, values)
                if abs((b.total_due or 0) - (due0 or 0)) > 0.005:
                    raise ValueError(f"total due would change {due0} -> {b.total_due}")
            except Exception as e:                   # one bill that cannot be read is left as it is
                db.rollback()
                notes.append(f"bill #{b.id}: left as it was ({type(e).__name__}: {e})")
                continue
            if log:
                notes.append(f"bill #{b.id} ({b.label}): " + "; ".join(log))
        db.add(models.Setting(key=key, value="1"))
        db.add(models.AuditLog(action="est_onetime", details=("Bill signers (Prepared, checked and approved by): " + ("; ".join(notes) or "none needed"))[:4000]))
        db.commit()
        if notes:
            print("Bill signers: " + "; ".join(notes))
    except Exception as e:
        db.rollback()
        _note(db, f"Bill signers NOT put in (nothing changed): {type(e).__name__}: {e}")
    finally:
        db.close()


def summary_mirror(SessionLocal):
    """Lines and sections added to a bill's sheet (913 bill 10: VI VARIATION ORDER - 04 / Construction of Swimming
    Pool 312,000 on the Cost Proposal Log) put on the Summary that copies that sheet line by line, so its totals and
    TOTAL DUE take them in (7 Nov 2026). Draft bills only; each bill's change is written to the audit log."""
    key = "est_onetime_summary_mirror_20261107"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import est_bills as EB
        notes = []
        for b in db.query(EB.EstBill).filter(EB.EstBill.status == "Draft").all():
            fmt = db.get(EB.EstBillFormat, b.format_id)
            if not fmt:
                continue
            inputs = EB._inputs(b)
            try:
                new, added = EB._mirror_repair(fmt, json.loads(json.dumps(inputs)))
            except Exception as e:                   # one bill that cannot be read is left as it is
                notes.append(f"bill #{b.id}: left as it was ({type(e).__name__})")
                continue
            if not added:
                continue
            due0, wd0 = b.total_due, b.work_done
            EB._undo_skip()                          # a fix at the deploy is not anyone's step to undo
            model = EB._bill_model(fmt, new)
            new, values = EB._calc(model, new)
            b.inputs = json.dumps(new)
            EB._save_totals(b, model, values)
            notes.append(f"bill #{b.id} ({b.label}): {len(added)} added row(s) put on the Summary {[(a[0], a[1], a[2], a[3]) for a in added]}; "
                         f"total due {due0 or 0:,.2f} -> {b.total_due or 0:,.2f}, work done {wd0 or 0:,.2f} -> {b.work_done or 0:,.2f}")
        db.add(models.Setting(key=key, value="1"))
        db.add(models.AuditLog(action="est_onetime", details=("Summary copies of added lines: " + ("; ".join(notes) or "none needed"))[:4000]))
        db.commit()
        if notes:
            print("Summary copies of added lines: " + "; ".join(notes))
    except Exception as e:
        db.rollback()
        _note(db, f"Summary copies of added lines NOT put in (nothing changed): {type(e).__name__}: {e}")
    finally:
        db.close()


# The one project found (01/12/2026, every project checked: every other upload is a bill sent before the app -
# 912, 913, 914, 915, 919, 908, 909): 925's "925_Interim Bill 01_01-12-26.xlsx" (upload 87) taken as "Previous bills -
# Bill 1", its IPA 1 (bill 57) still a Draft; IPA 1 must come to the file's own total due 107,569.00.
# (project code, upload id, bill id, total due IPA 1 must come to)
TEMPLATE_BILL1 = [("925", 87, 57, 107569.00)]


def template_bill1(SessionLocal, cases=None):
    """925's bill format taken as "Previous bills - Bill 1" (01/12/2026: "Upload bill format is a TEMPLATE ONLY. It
    is never a bill"): the upload made the template (its figures as IPA 1) and its Draft made again as IPA 1 - every
    Previous 0, the Change Contractor Fee 520.00 claimed in IPA 1, total due 107,569.00. Only the case named (an upload
    of a genuine Bill 1 looks the same in the data, so nothing is guessed). Nothing changes unless IPA 1 comes to the
    figure named; a bill no longer a Draft is left for a person and said so. Not done -> tried again at the next start."""
    # a new mark: the first try (deployed 01/12/2026 13:32) stopped itself on 925 - IPA 1 came to 126,460.00, the
    # advance payment line of APP A having been emptied - and marked itself done
    key = "est_onetime_template_fees_20261201"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import est_bills as EB
        import estimation as E
        notes, review, retry = [], [], False
        for code, fid, bid, due in (cases or TEMPLATE_BILL1):
            f, b = db.get(EB.EstBillFormat, fid), db.get(EB.EstBill, bid)
            p = db.get(E.EstProject, f.project_id) if f else None
            if not (f and b and p and (p.code or "") == code and b.format_id == f.id):
                continue                              # not this database (a test copy without it): nothing to do
            if (f.role or "").startswith("template"):
                continue                              # done already
            if b.status not in EB.OPEN_STATUS:
                review.append(f"Project {code} bill {b.label or b.seq} is {b.status} - not changed, for a person to look at")
                continue
            EB._undo_skip()
            try:
                was, now, old = EB.redo_first_bill(db, f, b)
                if abs((now or 0) - due) > 0.005:
                    raise ValueError(f"IPA 1 would total {now or 0:,.2f}, not {due:,.2f}")
            except Exception as e:
                db.rollback()
                EB._MODEL_CACHE.pop(fid, None); EB._LIST_CACHE.pop(fid, None)   # the template as it is in the database
                for k_ in [k_ for k_ in EB._EXP_CACHE if k_[0] == fid]:
                    EB._EXP_CACHE.pop(k_, None)
                retry = True
                review.append(f"Project {code} bill {b.label or b.seq}: NOT changed ({type(e).__name__}: {e}) - tried again at the next start")
                continue
            db.add(models.Setting(key=f"est_template_bill1_backup_{b.id}", value=json.dumps({"inputs": old, "total_due": was, "format_role": ""})))
            line = (f"Project {code}: {f.filename} is the bill format (template), not a previous bill; its Draft bill made again as IPA 1 "
                    f"from it - total due {was or 0:,.2f} -> {now or 0:,.2f}")
            db.add(models.AuditLog(action="est_bill_template_fix", details=line[:2000]))
            db.commit()
            notes.append(line)
        if retry:
            _note(db, "Bill format taken as a previous bill: " + "; ".join(review))
            return
        db.add(models.Setting(key=key, value="1"))
        db.add(models.AuditLog(action="est_onetime", details=("Bill formats taken as previous bills: " + ("; ".join(notes) or "none to fix")
                                                              + (" | for a person to look at (not changed): " + "; ".join(review) if review else ""))[:4000]))
        db.commit()
        for x in notes + review:
            print("Template / IPA 1: " + x)
    except Exception as e:
        db.rollback()
        _note(db, f"Bill formats taken as previous bills NOT fixed (nothing changed): {type(e).__name__}: {e}")
    finally:
        db.close()


def template_fees_strip(SessionLocal):
    """Templates uploaded before their authority payments were taken out (01/12/2026 rule: the template holds none):
    the APP B lines out of the template; every bill on it keeps them as its own, so nothing it shows or prints
    moves (925: IPA 1, Awaiting approval, keeps the Change Contractor Fee 520.00 and its 107,569.00). Not done when
    a total would move - said in the activity log for a person, tried again at the next start."""
    key = "est_onetime_template_strip_20261201"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import est_bills as EB
        import estimation as E
        notes, retry = [], False
        for (fid,) in db.query(EB.EstBillFormat.id).filter(EB.EstBillFormat.role.in_(EB.TEMPLATE_ROLES + ("template_old",))).all():
            f = db.get(EB.EstBillFormat, fid)
            p = db.get(E.EstProject, f.project_id)
            code = (p.code if p else "") or f"#{f.project_id}"
            EB._undo_skip()
            try:
                res = EB.template_fees_out(db, f)
                if not res:
                    continue
                found, kept = res
                line = (f"Project {code}: the authority payments taken out of the primary template {f.filename} "
                        f"({len(found)} line(s), {sum(x['amount'] for x in found if isinstance(x.get('amount'), (int, float))):,.2f}); "
                        + ("kept on " + ", ".join(f"bill {l} (total due {t or 0:,.2f}, not changed)" for l, t in kept) if kept else "no bill made on it yet"))
                db.add(models.AuditLog(action="est_bill_template_fix", details=line[:2000]))
                db.commit()
                notes.append(line)
            except Exception as e:
                db.rollback()
                for c_ in (EB._MODEL_CACHE, EB._LIST_CACHE):
                    c_.pop(fid, None)
                for k_ in [k_ for k_ in EB._EXP_CACHE if k_[0] == fid]:
                    EB._EXP_CACHE.pop(k_, None)
                retry = True
                notes.append(f"Project {code}: template {f.filename} NOT changed ({type(e).__name__}: {e})")
        if retry:
            _note(db, "Authority payments out of the templates: " + "; ".join(notes))
            return
        db.add(models.Setting(key=key, value="1"))
        db.add(models.AuditLog(action="est_onetime", details=("Authority payments out of the templates: " + ("; ".join(notes) or "none to do"))[:4000]))
        db.commit()
        for x in notes:
            print("Template fees: " + x)
    except Exception as e:
        db.rollback()
        try:
            import est_bills as EB
            EB._MODEL_CACHE.clear(); EB._LIST_CACHE.clear(); EB._EXP_CACHE.clear()
        except Exception:
            pass
        _note(db, f"Authority payments out of the templates NOT done (nothing changed): {type(e).__name__}: {e}")
    finally:
        db.close()


VO908_CASE = {"label": "9", "format_id": 86}           # the bill and format it was checked against (908 Interim Bill 9)


def vo908_v03(SessionLocal):
    """908: VO-03 (IC/908/VOR-03/26, 21 items, 97,585.65) put in full into the Amendment Log of the bill being made
    (04/12/2026, asked for by the office with the file 908_-V03-_Additional_works_R5.xlsx) - exactly as "Import VO
    file" does it, from the figures read out of that file (deploy/vo908_v03_r5.json). Only when the bill is still being
    made, has no VO-03 on it yet, and the register's V03 is this project's and not rejected; otherwise nothing."""
    key = "est_onetime_vo908_v03_20261204"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        import datetime as dt
        import estimation as E
        import est_bills as EB
        import est_vobill as VB
        import est_bills_engine as BE
        p = db.query(E.EstProject).filter(E.EstProject.code == "908").first()
        if not p:
            return                                       # not this database (a test copy)
        v = db.query(E.EstVariation).filter(E.EstVariation.project_id == p.id, E.EstVariation.ref == "V03").first()
        bills = db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id, EB.EstBill.status.in_(EB.OPEN_STATUS)).order_by(EB.EstBill.id.desc()).all()
        if not v or len(bills) != 1:
            _note(db, f"908 VO-03 NOT imported (nothing changed): {'no V03 in the register' if not v else f'{len(bills)} bills being made'}")
            return
        b = bills[0]
        if str(b.label).strip() != VO908_CASE["label"] or b.format_id != VO908_CASE["format_id"]:
            _note(db, f"908 VO-03 NOT imported (nothing changed): the bill being made is {b.label} on format {b.format_id}, not Interim Bill 9 - use Import VO file")
            return
        fmt = db.get(EB.EstBillFormat, b.format_id)
        inputs = EB._inputs(b)
        import re as _re
        model = EB._bill_model(fmt, inputs)
        am = VB.amend_table(model)
        vals = BE.calculate(model, inputs).get(am["sheet"], {}) if am else {}
        if any(isinstance(x, str) and _re.search(r"\bVO-?\s*0?3\b|VOR-?\s*0?3|\bV0?3\b", x, _re.I) for x in vals.values()):
            db.add(models.Setting(key=key, value="VO-03 already typed on the bill")); db.commit()
            _note(db, "908 VO-03 NOT imported: the Amendment Log already has a VO-03 (typed by hand) - nothing changed")
            return
        data = json.load(open(os.path.join(DEPLOY, "vo908_v03_r5.json")))
        parsed = data["parsed"]
        parsed["cover"]["date"] = dt.date.fromisoformat(parsed["cover"]["date"]) if parsed["cover"].get("date") else None
        try:
            pv = VB.read(db, b, fmt, inputs, None, data["file"], v.id, "", parsed=parsed)
            if pv["mode"] != "new":
                db.add(models.Setting(key=key, value="already on the bill")); db.commit()
                return
            # first on a copy: the Summary line must land on APP A-Summary, as checked for this bill
            _i, where, _a = VB.insert_block(fmt, json.loads(json.dumps(inputs)), pv)
            if not where or where[0] != "APP A-Summary":
                raise ValueError(f"the summary line would go on {where[0] if where else 'no sheet'}, not APP A-Summary")
            VB.apply(db, b, fmt, pv, None, "Office (from the VO-03 file)")
        except Exception as e:
            db.rollback()
            _note(db, f"908 VO-03 NOT imported (nothing changed): {getattr(e, 'detail', None) or e}")
            return
        db.add(models.Setting(key=key, value="1"))
        db.commit()
        print(f"908 VO-03 imported into bill {b.id} ({pv['count']} lines, {pv['total']:,.2f}, {pv['state']})")
    finally:
        try:
            import est_bills as EB
            EB._WHY.set(None)                            # the undo label of this import is not left for later changes
        except Exception:
            pass
        db.close()


NONREC_LPO = "IC/LPO/20260159"          # 909's steel LPO: its 25% advance is a payment milestone, not recovered (owner 11/12/2026)


def nonrec_advance(SessionLocal, lpo=NONREC_LPO):
    """The 909 steel LPO was set to "a fixed % - 0" with the advance typed back on IPC 2 (10,000) to get the right
    total. It is "Not recovered": IPC 2 then reads recovery 0.00, certified to date 20,000.00, previously certified
    10,000.00 (PC 01 Advance), due 10,000.00 + VAT = 10,500.00 - the same total as before. Only when that total does
    not change and IPC 2 is not paid."""
    import estimation as E
    key = "est_nonrec_lpo_20261211"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        s = db.query(E.EstSub).filter(E.EstSub.lpo == lpo).first()
        if not s:
            return
        pcs = db.query(E.EstSubPC).filter(E.EstSubPC.sub_id == s.id).order_by(E.EstSubPC.seq).all()
        before = {c["id"]: c["payable"] for c in E.sub_chain(pcs, s)}
        old = {"mode": s.adv_rec_mode, "pct": s.adv_rec_pct, "pcs": {p.id: [p.adv_rec_cum, p.adv_auto] for p in pcs}}
        s.adv_rec_mode, s.adv_rec_pct = "none", None
        for p in pcs:
            if (p.status or "") not in E.LOCKED_STATUS:
                p.adv_rec_cum, p.adv_auto = 0.0, True
        db.flush()
        E._refill_sub(db, s.id)
        after = {c["id"]: c["payable"] for c in E.sub_chain(pcs, s)}
        moved = {i: (before[i], after.get(i)) for i in before if abs((before[i] or 0) - (after.get(i) or 0)) > 0.005}
        if moved:
            db.rollback()
            _note(db, f"{lpo} not set to 'Not recovered': the certificates' totals would change {moved}")
            return
        db.add(models.AuditLog(action="est_sub_saved", details=f"{lpo}: advance set to Not recovered (part of the payment terms) - totals unchanged; was {json.dumps(old)}"))
        db.add(models.Setting(key=key, value=json.dumps(old)))
        db.commit()
    except Exception as e:
        db.rollback()
        _note(db, f"{lpo} not set to 'Not recovered': {e}")
    finally:
        db.close()


STORE_MOBILE = ("050 154 3164", ("0566826227", "94039202"))   # the store keeper's number (owner 15/12/2026)


def store_mobile(SessionLocal, new=STORE_MOBILE[0], old=STORE_MOBILE[1]):
    """The LPO's contact number for the store keeper came from the engineer list and the Store site, which held an
    old number (and a short one). The right one is put there - matched by the old numbers, not by a name - so every
    new LPO brings it by itself. Once."""
    import re as _re
    key = "store_mobile_20261215"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        dig = lambda m: _re.sub(r"\D", "", m or "")
        hit = lambda m: dig(m) and any(dig(m).endswith(o.lstrip("0")) for o in old)
        done = []
        for e in db.query(models.Engineer).all():
            if hit(e.mobile):
                done.append(f"engineer list {e.name}: {e.mobile}"); e.mobile = new
        for st in db.query(models.Site).all():
            if hit(st.incharge_mobile):
                done.append(f"site {st.code} in-charge {st.incharge}: {st.incharge_mobile}"); st.incharge_mobile = new
        db.add(models.AuditLog(action="engineer_saved", details=f"Contact number set to {new} (was: {'; '.join(done) or 'nothing matched'})"))
        db.add(models.Setting(key=key, value=json.dumps(done)))
        db.commit()
    except Exception as e:
        db.rollback()
        _note(db, f"store keeper's number not set: {e}")
    finally:
        db.close()


FIRST_YEAR_FIX = ("IC024", "2026-11-09", "2026-11-22")


def leave_personal_unpaid(SessionLocal, emp_no=FIRST_YEAR_FIX[0], frm=FIRST_YEAR_FIX[1], to=FIRST_YEAR_FIX[2]):
    """Owner, 31/12/2026: leave entered as annual vacation before one year of service was in fact unpaid leave for a
    personal reason (entered wrongly). Its days become plain "Unpaid leave" - out of gratuity service, as any unpaid
    leave. Pay and the leave balance do not change (they were unpaid leave already). Only those days, only once."""
    from datetime import date as _d
    key = "leave_personal_unpaid_20261231"
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == key).first():
            return
        e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
        done = []
        if e:
            rows = (db.query(models.StaffLeave)
                      .filter(models.StaffLeave.employee_id == e.id, models.StaffLeave.on_date >= _d.fromisoformat(frm),
                              models.StaffLeave.on_date <= _d.fromisoformat(to)).all())
            spells = set()
            for r in rows:
                if "before one year of service" in (r.reason or ""):
                    r.reason = "Unpaid leave - personal (corrected 31/12/2026: not annual leave)"
                    done.append(r.on_date.strftime("%d/%m/%Y"))
                    if (r.batch or "").startswith("lr") and r.batch[2:].isdigit():
                        spells.add(int(r.batch[2:]))
            for lr in db.query(models.LeaveRecord).filter(models.LeaveRecord.id.in_(spells or {0})).all():
                lr.leave_type = "unpaid"           # the leave register says so too (it is no annual leave)
                lr.remark = ((lr.remark or "") + " - unpaid leave, personal (corrected 31/12/2026)").strip(" -")
        db.add(models.AuditLog(action="staff_leave_saved",
                               details=f"{emp_no}: {len(done)} day(s) {frm} to {to} set to unpaid leave (personal) - were entered as vacation before one year"))
        db.add(models.Setting(key=key, value=json.dumps(done)))
        db.commit()
    except Exception as ex:
        db.rollback()
        _note(db, f"leave correction not made: {ex}")
    finally:
        db.close()


def run(SessionLocal):
    raida_groups(SessionLocal)
    abaad_whole(SessionLocal)
    summary_mirror(SessionLocal)
    bill_signers(SessionLocal)
    template_bill1(SessionLocal)
    template_fees_strip(SessionLocal)
    vo908_v03(SessionLocal)
    nonrec_advance(SessionLocal)
    store_mobile(SessionLocal)
    leave_personal_unpaid(SessionLocal)
    import visa
    visa.tidy_names(SessionLocal)
