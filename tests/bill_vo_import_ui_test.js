// Work done (04/12/2026): "Import VO file" on the Amendment Log - pick the variation, the file; the preview shows
// the checks, the heading, sub-headings and all 21 lines; Confirm puts them in, marked Awaiting approval with no %
// field, the heading with its sub-total; a file of another project is refused in plain words.
//   python3 tests/make_ipa_908.py /tmp/claude-0/bills/ipa-908.xlsx
//   python3 tests/make_vo_908.py /tmp/claude-0/bills/908-V03-R5.xlsx ; python3 tests/make_vo_908.py /tmp/claude-0/bills/913-V03.xlsx 913
//   BASE=http://127.0.0.1:8032 node tests/bill_vo_import_ui_test.js
const { chromium } = require('playwright');
const B = process.env.BASE || 'http://127.0.0.1:8032', SH = process.env.SHOTS || '/tmp/claude-0/vo_', D = '/tmp/claude-0/bills/';
let bad = 0; const ck = (n, ok, i) => { if (!ok) bad++; console.log((ok ? 'PASS ' : 'FAIL ') + n + (ok ? '' : '  ' + JSON.stringify(i === undefined ? '' : i).slice(0, 400))); };
const sleep = ms => new Promise(r => setTimeout(r, ms));
(async () => {
  const br = await chromium.launch(); const ctx = await br.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2 }); const p = await ctx.newPage();
  const errs = []; p.on('pageerror', e => errs.push(e.message));
  await p.goto(B + '/portal/est-app.html?view=projects'); await p.fill('#lg-u', 'admin'); await p.fill('#lg-p', 'changeme123'); await p.click('#lg-go'); await sleep(1500);
  const api = (path, method = 'GET', body) => p.evaluate(async ([path, method, body]) => { const r = await fetch(path, { method, headers: { Authorization: 'Bearer ' + sessionStorage.getItem('infinia_token'), 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined }); return r.json(); }, [path, method, body]);
  const P = (await api('/store/est/meta')).projects.find(x => x.code === '908').id;
  await api(`/store/est/projects/${P}`, 'PATCH', { plot_no: '3471008' });
  const v = await api('/store/est/variations', 'POST', { project_id: P, seq: 40, ref: 'V40', title: 'VARIATION FOR ADDITIONAL WORK', status: 'Submitted', submitted_amount: 97585.65 });
  await p.evaluate(([pid]) => { localStorage.setItem('est_pid', pid); localStorage.setItem('est_sec', 'bills.ipa'); }, [P]); await p.reload(); await sleep(2500);
  await p.click('#ipa-up'); await sleep(600);
  await p.setInputFiles('#fm-file', D + 'ipa-908.xlsx');
  await p.click('#fm-figs [data-v="no"]').catch(() => {}); await p.click('#m-save'); await sleep(3500);
  if (!(await p.$('#modal.hide'))) { await p.click('#fee-no').catch(() => {}); await sleep(1500); }
  await p.click('#ipa-new'); await sleep(3000);
  await p.click('#ipa-nav [data-step="work"]'); await sleep(1200);
  const btn = await p.$('[data-voimp="Amendment Log"]');
  ck('Work done: "Import VO file" on the Amendment Log', !!btn);
  await btn.click(); await sleep(800);
  const opts = await p.$$eval('#vo-var option', os => os.map(o => o.textContent));
  ck('the variations listed are this project\'s register', opts.some(t => /^V40 - VARIATION FOR ADDITIONAL WORK \(Submitted/.test(t)), opts.slice(0, 5));
  await p.selectOption('#vo-var', String(v.id));
  await p.setInputFiles('#vo-file', D + '913-V03.xlsx');
  await p.click('#m-save'); await sleep(1500);
  const t913 = await p.textContent('.toast').catch(() => '');
  ck('a 913 file: "This VO belongs to project 913, not 908."', /This VO belongs to project 913, not 908\./.test(t913), t913);
  // the number in the register (V40) is not VO-03: picked the right one for the file
  await p.evaluate(async ([id]) => { await fetch(`/store/est/variations/${id}`, { method: 'PATCH', headers: { Authorization: 'Bearer ' + sessionStorage.getItem('infinia_token'), 'Content-Type': 'application/json' }, body: JSON.stringify({ ref: 'V03' }) }); }, [v.id]);
  ck('the form stays open after a refused file, to pick the right one', !(await p.$('#modal.hide')) && !!(await p.$('#vo-file')));
  await p.setInputFiles('#vo-file', D + '908-V03-R5.xlsx');
  await p.click('#m-save'); await sleep(2500);
  const title = await p.textContent('#m-title');
  const body = await p.textContent('#m-body');
  ck('preview: "Import VO-03 - check, then Confirm"', /Import VO-03/.test(title), title);
  ck('preview: the checks (project 908, 21 items = GRAND TOTAL 97,585.65) and Awaiting approval', /Project 908/.test(body) && /21 items add up to 97,585.65 = GRAND TOTAL 97,585.65/.test(body) && /Awaiting approval/.test(body), body.slice(0, 500));
  const prevRows = await p.$$eval('table.vo-prev tbody tr', rs => rs.length);
  ck('preview: 3 sub-headings + 21 lines', prevRows === 24, prevRows);
  await p.screenshot({ path: SH + 'a_preview.png' });
  await p.click('#m-save'); await sleep(3000);
  const toastT = await p.textContent('.toast').catch(() => '');
  ck('Confirm: "VO-03 imported: 21 lines, 97,585.65" with Undo', /VO-03 imported: 21 lines, 97,585\.65/.test(toastT), toastT);
  const aw = await p.$$eval('#ipa-secs tr.vo-awaiting', rs => rs.length);
  const inputs = await p.$$eval('#ipa-secs tr.vo-awaiting input.ipa-in', rs => rs.length);
  ck('20 lines greyed "Awaiting approval", no % field on them (item 9 Absorbed)', aw === 20 && inputs === 0 && (await p.$$('#ipa-secs tr.vo-absorbed')).length === 1, { aw, inputs });
  const hd = await p.$$eval('#ipa-secs tr.hd', rs => rs.map(r => r.textContent.replace(/\s+/g, ' ').trim()));
  ck('the VO heading on the screen with its sub-total', hd.some(t => /^VO-03 – VARIATION FOR ADDITIONAL WORK \(IC\/908\/VOR-03\/26\)/.test(t)), hd);
  const row = await p.$('#ipa-secs tr.vo-awaiting'); if (row) await row.scrollIntoViewIfNeeded();
  await p.screenshot({ path: SH + 'b_work.png' });
  ck('no script errors', !errs.length, errs);
  await br.close(); console.log(bad ? `${bad} FAILED` : 'ALL PASS'); process.exit(bad ? 1 : 0);
})();
