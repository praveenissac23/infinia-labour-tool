// Bills tab (01/12/2026): "Upload bill format" is a template only - asked once whether its figures are IPA 1's;
// it shows under "Bill format (template)", never under "Previous bills (uploaded)"; + New bill makes IPA 1 with
// the file's total; "Upload previous bill" is there for bills from before the app.
//   python3 tests/make_ipa_925.py /tmp/claude-0/bills/ipa01-925.xlsx ; BASE=http://127.0.0.1:8032 node tests/bill_template_ui_test.js
const { chromium } = require('playwright');
const B = process.env.BASE || 'http://127.0.0.1:8032', SH = process.env.SHOTS || '/tmp/claude-0/tpl_', F = process.env.BILL || '/tmp/claude-0/bills/ipa01-925.xlsx';
let bad = 0; const ck = (n, ok, i) => { if (!ok) bad++; console.log((ok ? 'PASS ' : 'FAIL ') + n + (ok ? '' : '  ' + JSON.stringify(i === undefined ? '' : i).slice(0, 400))); };
const sleep = ms => new Promise(r => setTimeout(r, ms));
(async () => {
  const br = await chromium.launch(); const ctx = await br.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 }); const p = await ctx.newPage();
  const errs = []; p.on('pageerror', e => errs.push(e.message));
  await p.goto(B + '/portal/est-app.html?view=projects'); await p.fill('#lg-u', 'admin'); await p.fill('#lg-p', 'changeme123'); await p.click('#lg-go'); await sleep(1500);
  const api = (path, method = 'GET', body) => p.evaluate(async ([path, method, body]) => { const r = await fetch(path, { method, headers: { Authorization: 'Bearer ' + sessionStorage.getItem('infinia_token'), 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined }); return r.json(); }, [path, method, body]);
  await api('/store/est/projects', 'POST', { code: '925', name: 'Proposed (G+1+R) Residential Villa on Plot No. 3471006 (VE 225)', client: 'Test client' });
  const P = (await api('/store/est/meta')).projects.find(x => x.code === '925').id;
  await p.evaluate(([pid]) => { localStorage.setItem('est_pid', pid); localStorage.setItem('est_sec', 'bills.ipa'); }, [P]); await p.reload(); await sleep(2500);
  ck('no bill format yet: Upload bill format and Upload previous bill offered', !!(await p.$('#ipa-up')) && !!(await p.$('#ipa-upprev')));
  await p.click('#ipa-up'); await sleep(600);
  await p.setInputFiles('#fm-file', F);
  await p.click('#m-save'); await sleep(900);
  const msg = await p.textContent('.toast').catch(() => '');
  ck('the IPA 1 question must be answered before uploading', /IPA 1/.test(msg) && !(await p.$('#modal.hide')), msg);
  await p.screenshot({ path: SH + 'a_upload.png' });
  await p.click('#fm-figs [data-v="yes"]'); await p.click('#m-save'); await sleep(3500);
  const q = await p.textContent('#m-title');
  ck('asked: "1 authority payment found (520.00). Add it to IPA 1?"', /^1 authority payment found \(520\.00\)\. Add it to IPA 1\?$/.test(q.trim()), q);
  await p.screenshot({ path: SH + 'a2_fees_question.png' });
  await p.click('#m-save'); await sleep(2500);
  const txt = await p.textContent('#est-main, body');
  ck('it shows as the "Primary template", in use, with the file\'s figures for IPA 1, Open and Replace', /Primary template/.test(txt) && /in use/.test(txt) && /the file's figures/.test(txt) && !!(await p.$('[data-fmdel]')));   // no bill on it yet: it can be deleted
  ck('...and not under "Previous bills (uploaded)"', !/Previous bills \(uploaded\)/.test(txt));
  ck('...Upload bill format gives way to Replace on the card', !(await p.$('#ipa-up')) && !!(await p.$('[data-tplrep]')));
  await p.screenshot({ path: SH + 'b_tab.png' });
  await p.click('#ipa-new'); await sleep(3000);
  const b = await p.evaluate(() => IPA.bill);
  ck('+ New bill: IPA 1, no previous payments, the fee claimed in it, nothing in earlier bills',
     String(b.label) === '1' && b.fees[0].total === 520 && !b.fees[0].earlier.length && !b.payments[0].rows.some(x => /(payment|ipa|bill|certificate|application)\D*\d/i.test(String(x.desc.value || "")) && !/advance/i.test(String(x.desc.value || ""))), [b.label, b.fees[0].total, b.fees[0].earlier]);
  await p.click('#ipa-nav [data-step="fees"]'); await sleep(800);
  await p.screenshot({ path: SH + 'c_ipa1_fees.png' });
  const side = await p.textContent('#ipa-nav');
  ck('the side panel: TOTAL DUE THIS BILL = the file\'s total (377,720.00 in this file)', /377,720\.00/.test(side), side.slice(-200));
  ck('no script errors', !errs.length, errs);
  await br.close(); console.log(bad ? `${bad} FAILED` : 'ALL PASS'); process.exit(bad ? 1 : 0);
})();
