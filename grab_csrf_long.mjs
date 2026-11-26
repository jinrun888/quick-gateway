// grab_csrf_long.mjs —— 给新号抓 csrf，等待更久 + 逐步打印
// 用法: node grab_csrf_long.mjs <idx>
import { chromium } from 'playwright';
import fs from 'node:fs';
import path from 'node:path';

const CHROME = process.env.USERPROFILE + '\\AppData\\Local\\ms-playwright\\chromium-1248\\chrome-win64\\chrome.exe';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const idx = Number(process.argv[2]);
const rec = JSON.parse(fs.readFileSync(`qr_${idx}.json`, 'utf8'));
const ACC = rec.quickAccountId;
const PROFILE = path.resolve('qprofiles', `q_${idx}`);
const CHAT = `https://quick.aws.com/sn/account/${ACC}/start/chat`;

let wsUrl = '';
const ctx = await chromium.launchPersistentContext(PROFILE, {
  headless: true, executablePath: CHROME,
  viewport: { width: 1280, height: 900 }, locale: 'en-US',
  args: ['--disable-blink-features=AutomationControlled'],
});
const page = ctx.pages()[0] || (await ctx.newPage());
page.on('websocket', (ws) => {
  if (/ChatBidirectionalStream/.test(ws.url()) && !wsUrl) wsUrl = ws.url();
});
const body = async () => (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').trim();

console.log(`[${idx}] ${rec.email} acc=${ACC}`);
await page.goto(CHAT, { waitUntil: 'domcontentloaded', timeout: 90000 }).catch(() => {});

for (let t = 0; t < 12; t++) {
  await sleep(5000);
  if (wsUrl) { console.log(`  +${(t + 1) * 5}s: WS 出现`); break; }
  const txt = await body();
  const ta = await page.locator('textarea').count();
  console.log(`  +${(t + 1) * 5}s: textlen=${txt.length} textarea=${ta} url=${page.url().slice(-30)}`);
  if (txt.length) console.log('        ', txt.slice(0, 120));
  // 点掉可能的引导
  for (const nm of [/^Skip$/i, /^Got it$/i, /^Dismiss$/i, /^Not now$/i]) {
    const b = page.getByRole('button', { name: nm }).first();
    if (await b.count()) { await b.click({ timeout: 1500 }).catch(() => {}); await sleep(600); }
  }
  if (ta) {
    const p = page.locator('textarea').first();
    await p.click({ force: true }).catch(() => {});
    await p.fill('hi').catch(() => {});
    await sleep(400);
    await page.keyboard.press('Enter').catch(() => {});
  }
}

const m = wsUrl.match(/mbtc=([^&]+)/);
if (!m) {
  console.log('  ❌ 仍无 csrf | url=', page.url().slice(0, 100));
  console.log('  页面:', (await body()).slice(0, 200));
  await ctx.close();
  process.exit(2);
}
const csrf = decodeURIComponent(m[1]);
const cookies = await ctx.cookies();
console.log(`  ✅ csrf=${csrf.slice(0, 16)}… cookies=${cookies.length}`);

const q = encodeURIComponent(csrf);
const r = await page.evaluate(async ({ a, q }) => {
  const u = `/sn/account/${a}/qbsproxy/quicksight/agenticmetering/v1/get-available-entitlement-units?unitType=AUTOMATION_AGENT_HOUR_UNIT&mbtc=${q}`;
  const res = await fetch(u, { credentials: 'include' });
  return { s: res.status, t: await res.text() };
}, { a: ACC, q }).catch(() => null);
let quota = null;
if (r && r.s === 200) {
  const j = JSON.parse(r.t);
  const e = (j.entitlements || [])[0] || {};
  quota = { availableMins: e.numMinsAvailable, provisionedMins: e.numMinsProvisioned };
  console.log('  额度:', JSON.stringify(quota));
}

const list = JSON.parse(fs.readFileSync('accounts.json', 'utf8'));
const entry = {
  idx, email: rec.email, pwd: rec.pwd, accountId: ACC, profile: PROFILE, csrf,
  cookies: cookies.map((c) => ({ name: c.name, value: c.value, domain: c.domain, path: c.path })),
  quota, csrfAt: new Date().toISOString(),
};
const i2 = list.findIndex((x) => x.idx === idx);
if (i2 >= 0) list[i2] = { ...list[i2], ...entry };
else list.push(entry);
list.sort((a, b) => a.idx - b.idx);
fs.writeFileSync('accounts.json', JSON.stringify(list, null, 2));
console.log('  已写入 accounts.json，共', list.length, '个');
await ctx.close();
