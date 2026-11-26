// signup_profile.mjs —— 注册 + 落地 profile + 导出凭据（一条龙）
//
// 相比 quick_full.mjs 的改动:
//   ① 每号一个持久化 profile：qprofiles/q_<idx>
//   ② 注册完成落到 quick 后，抓 cookie + csrf，写 accounts.json
//   ③ 顺便读一次真实额度（agent 分钟）
//
// 用法: node signup_profile.mjs <idx>   [RELAY=http://...] [HEADLESS=1]
import { chromium } from 'playwright';
import fs from 'node:fs';
import path from 'node:path';

const CHROME = process.env.USERPROFILE + '\\AppData\\Local\\ms-playwright\\chromium-1248\\chrome-win64\\chrome.exe';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const RELAY = process.env.RELAY || '';

const POOL_FILE = process.env.POOL_FILE || 'pool_new_alive_url.json';
const BASE_IDX = Number(process.env.BASE_IDX || 0);
const pool = JSON.parse(fs.readFileSync(POOL_FILE, 'utf8'));
const idx = Number(process.argv[2]);
const poolIdx = idx - BASE_IDX;
const item = pool[poolIdx];
if (!item) throw new Error('无此下标: ' + idx + ' (poolIdx=' + poolIdx + ', pool=' + pool.length + ')');

const EMAIL = item.email;
const CODE_URL = item.url;
const PWD = 'Qk' + Math.random().toString(36).slice(2, 10) + '!9a';
const NAMES = [['Daniel','Reeves'],['Marcus','Webb'],['Elena','Foster'],['Victor','Hale'],
               ['Nadia','Brooks'],['Simon','Pierce'],['Laura','Mendez'],['Owen','Blair']];
const [FIRST, LAST] = NAMES[idx % NAMES.length];
const TAG = String(idx);
const OUT = `qr_${TAG}.json`;
const PROFILE_DIR = path.resolve('qprofiles', `q_${TAG}`);
fs.mkdirSync(PROFILE_DIR, { recursive: true });

const SIGNUP = 'https://signup.aws.amazon.com/billing/signup/service?app=AmazonQuickSuite&tier=free&funnel=boost';
const log = (...a) => console.log(`  [${TAG}]`, ...a);

const R = { idx, email: EMAIL, pwd: PWD, name: `${FIRST} ${LAST}`, ok: false, stage: 'start', steps: [], api: [] };
const mark = (k, v) => { R.steps.push({ [k]: String(v).slice(0, 700) }); log(k + ':', String(v).slice(0, 130)); };
const save = () => fs.writeFileSync(OUT, JSON.stringify(R, null, 2));

// mail.tm 取码（env: MAILTM_TOKEN / MAILTM_BASE）
async function pollCodeMailtm(maxMin = 6) {
  const BASE = process.env.MAILTM_BASE || 'https://api.mail.tm';
  const TOK = process.env.MAILTM_TOKEN || '';
  for (let i = 0; i < maxMin * 10; i++) {
    try {
      const r = await fetch(BASE + '/messages', { headers: { authorization: 'Bearer ' + TOK, accept: 'application/json' } });
      const list = await r.json();
      for (const m of Array.isArray(list) ? list : []) {
        const d = await (await fetch(BASE + '/messages/' + m.id, { headers: { authorization: 'Bearer ' + TOK } })).json();
        const blob = ((d.subject || '') + ' ' + (d.text || '') + ' ' + ((d.html || []).join(' ')));
        const hit = blob.match(/\b(\d{6})\b/);
        if (hit) { log('验证码', hit[1]); return hit[1]; }
      }
    } catch (e) { }
    await sleep(6000);
  }
  return null;
}

const CODE_GAP = Number(process.env.CODE_GAP_SEC || 15) * 1000;
async function pollCode(maxMin = 6) {
  if (process.env.MAILTM_TOKEN) return await pollCodeMailtm(maxMin);
  const rounds = Math.max(1, Math.floor((maxMin * 60000) / CODE_GAP));
  for (let i = 0; i < rounds; i++) {
    try {
      const r = await fetch(CODE_URL, { headers: { accept: 'application/json' } });
      if (r.status === 403) { log('取码Key已失效(403)，停止轮询'); return null; }
      const j = await r.json();
      if (j.success && j.code && /^\d+$/.test(String(j.code))) { log('验证码', j.code); return String(j.code); }
    } catch {}
    await sleep(CODE_GAP);
  }
  return null;
}

const opts = {
  viewport: { width: 1440, height: 950 },
  locale: 'en-US',
  timezoneId: 'America/New_York',
  userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
  args: ['--disable-blink-features=AutomationControlled'],
  headless: process.env.HEADLESS === '1',
};
if (RELAY) opts.proxy = { server: RELAY };

const ctx = await chromium.launchPersistentContext(PROFILE_DIR, { executablePath: CHROME, ...opts });
const page = ctx.pages()[0] || (await ctx.newPage());
const body = async () => (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').trim();

let wsUrl = '';
page.on('websocket', (ws) => { if (/ChatBidirectionalStream/.test(ws.url())) wsUrl = ws.url(); });
page.on('response', async (res) => {
  const u = res.url();
  if (/billing\/signup\/rest|quick\.aws\.com\/sn\/account/i.test(u)) {
    let b = ''; try { b = (await res.text()).slice(0, 260); } catch {}
    R.api.push({ s: res.status(), u: u.slice(0, 120), b });
  }
});

async function waitState(timeoutMs = 40000) {
  const end = Date.now() + timeoutMs;
  while (Date.now() < end) {
    const t = await body();
    const pw = await page.locator('input[type="password"]').count();
    const num = await page.locator('input[inputmode="numeric"], input[autocomplete="one-time-code"]').count();
    if (/quick\.aws\.com/i.test(page.url()) || /I'm Quick/i.test(t)) return 'QUICK';
    if (/Security check|security challenge/i.test(t)) return 'CAPTCHA';
    if (/Continue with your existing Builder ID/i.test(t)) return 'CONFIRM_BUID';
    if (/Almost there|setting up your account/i.test(t)) return 'BOOTSTRAP';
    if (pw > 0) return 'PASSWORD';
    if (/verification code/i.test(t) || num > 0) return 'CODE';
    if (/Enter your name/i.test(t)) return 'NAME';
    if (/Get started|Email Continue/i.test(t)) return 'EMAIL';
    if (/ERR-\d+/.test(t)) return 'ERR:' + t.match(/ERR-\d+/)[0];
    await sleep(2000);
  }
  return 'TIMEOUT';
}

async function clickBtn(re) {
  const b = page.getByRole('button', { name: re });
  if (await b.count()) { await b.first().click().catch(() => {}); return true; }
  return false;
}

try {
  await page.goto(SIGNUP, { waitUntil: 'domcontentloaded', timeout: 90000 });
  await sleep(6000);
  for (const t of ['Accept', 'Decline', 'Dismiss']) {
    const b = page.getByRole('button', { name: t, exact: true });
    if (await b.count()) { await b.first().click().catch(() => {}); await sleep(400); break; }
  }

  const eb = page.locator('input[type="email"]');
  // 并发高时代理慢，30s 不够；先等 body 有内容，再等邮箱框
  await page.waitForFunction(() => document.body && document.body.innerText.length > 20,
    { timeout: 75000 }).catch(() => {});
  await eb.first().waitFor({ timeout: 75000 });
  await eb.first().fill(EMAIL);
  await clickBtn(/Continue/i);
  await sleep(6000);
  R.stage = 'email-submitted';

  const deadline = Date.now() + 9 * 60 * 1000;
  let last = '', nameTried = 0;
  while (Date.now() < deadline) {
    const st = await waitState(30000);
    if (st !== last) { mark('state', st); last = st; R.stage = st; }
    if (st === 'QUICK') break;
    if (st.startsWith('ERR:')) throw new Error(st);

    if (st === 'EMAIL') {
      const e2 = page.locator('input[type="email"]');
      if (await e2.count()) { await e2.first().fill(EMAIL); await clickBtn(/Continue/i); await sleep(5000); }
      continue;
    }
    if (st === 'NAME') {
      if (nameTried >= 2) throw new Error('姓名步骤反复失败');
      nameTried++;
      const t = page.locator('input[type="text"]:visible');
      const n = await t.count();
      if (n >= 2) { await t.nth(0).fill(FIRST); await t.nth(1).fill(LAST); }
      else if (n === 1) await t.nth(0).fill(`${FIRST} ${LAST}`);
      mark('name', `${FIRST} ${LAST} fields=${n}`);
      await sleep(700);
      await clickBtn(/Continue/i);
      await sleep(6000);
      continue;
    }
    if (st === 'CODE') {
      const c = await pollCode(6);
      if (!c) throw new Error('未收到验证码');
      await page.locator('input[inputmode="numeric"], input[autocomplete="one-time-code"], input[type="text"]:visible').first().fill(c);
      await clickBtn(/Continue|Verify/i);
      await sleep(9000);
      continue;
    }
    if (st === 'PASSWORD') {
      const pw = page.locator('input[type="password"]');
      const pc = await pw.count();
      for (let i = 0; i < pc; i++) await pw.nth(i).fill(PWD);
      const t2 = await body();
      const isLogin = /signin\.aws|\/login\?/i.test(page.url()) || /Sign in with your AWS Builder ID/i.test(t2);
      mark('pw', `fields=${pc} login=${isLogin}`);
      if (isLogin) { const b1 = page.getByRole('button', { name: /^Sign in$/i }); if (await b1.count()) await b1.first().click().catch(() => {}); else await clickBtn(/Sign in|Continue/i); }
      else await clickBtn(/Create|Continue|Sign up|Set/i);
      await sleep(11000);
      continue;
    }
    if (st === 'BOOTSTRAP') {
      const c = page.locator('input[name="privacyConsent"]');
      if (await c.count()) await c.first().check({ force: true }).catch(() => {});
      await sleep(600);
      await clickBtn(/^Continue$/i);
      await sleep(8000);
      continue;
    }
    if (st === 'CONFIRM_BUID') { await clickBtn(/^Continue$/i); mark('confirm-buid', 1); await sleep(9000); continue; }
    if (st === 'CAPTCHA') throw new Error('CAPTCHA');
    await sleep(2000);
  }

  R.finalUrl = page.url();
  R.finalText = (await body()).slice(0, 600);
  const m = R.finalUrl.match(/account\/(\d+)/);
  R.quickAccountId = m ? m[1] : '';
  R.ok = /quick\.aws\.com/i.test(R.finalUrl);
  mark('final', R.finalUrl.slice(0, 140));

  // ---- 关键：导出 profile 凭据 ----
  if (R.ok) {
    // 跳到 chat 页（注册后可能停在 /start）
    if (!/\/start\/chat/.test(page.url())) {
      await page.goto(`https://quick.aws.com/sn/account/${R.quickAccountId}/start/chat`, {
        waitUntil: 'domcontentloaded', timeout: 90000,
      }).catch(() => {});
      await sleep(9000);
    }
    // 关掉引导层
    for (let r = 0; r < 6; r++) {
      const skips = page.getByRole('button', { name: /^Skip$/i });
      let n = 0;
      for (let i = (await skips.count()) - 1; i >= 0; i--) {
        try { if (await skips.nth(i).isVisible()) { await skips.nth(i).click({ timeout: 1200 }); n++; await sleep(300); } } catch {}
      }
      if (!n) break;
    }
    // 触发一次 WS 以抓到 mbtc（csrf）
    for (let i = 0; i < 12 && !wsUrl; i++) {
      const ta = page.locator('textarea').first();
      if (await ta.count()) {
        await ta.click({ force: true }).catch(() => {});
        await ta.fill('hi').catch(() => {});
        await sleep(400);
        await page.keyboard.press('Enter').catch(() => {});
      }
      await sleep(3500);
    }
    const cookies = await ctx.cookies();
    const csrfM = wsUrl.match(/mbtc=([^&]+)/);
    R.csrf = csrfM ? decodeURIComponent(csrfM[1]) : '';
    R.wsUrl = wsUrl;

    // 读额度
    let quota = null;
    if (R.csrf) {
      try {
        const q = encodeURIComponent(R.csrf);
        const r = await page.evaluate(async ({ acc, q }) => {
          const u = `/sn/account/${acc}/qbsproxy/quicksight/agenticmetering/v1/get-available-entitlement-units?unitType=AUTOMATION_AGENT_HOUR_UNIT&mbtc=${q}`;
          const res = await fetch(u, { credentials: 'include' });
          return { s: res.status, t: await res.text() };
        }, { acc: R.quickAccountId, q });
        if (r.s === 200) {
          const j = JSON.parse(r.t);
          const e = (j.entitlements || [])[0] || {};
          const meta = j.subscriptionMetadata || {};
          quota = {
            subscriptionType: meta.subscriptionType,
            trialStatus: meta.freeTrialMetadata?.status,
            trialExpiry: meta.freeTrialMetadata?.expiryDate
              ? new Date(meta.freeTrialMetadata.expiryDate * 1000).toISOString() : null,
            provisionedMins: e.numMinsProvisioned,
            availableMins: e.numMinsAvailable,
          };
        }
        R.quota = quota;
      } catch (e) { log('额度读取失败', String(e.message).slice(0, 80)); }
    }

    // 写账号册
    const accFile = 'accounts.json';
    let list = [];
    try { list = JSON.parse(fs.readFileSync(accFile, 'utf8')); } catch {}
    const entry = {
      idx, email: EMAIL, pwd: PWD, accountId: R.quickAccountId,
      profile: PROFILE_DIR, csrf: R.csrf,
      cookies: cookies.map((c) => ({ name: c.name, value: c.value, domain: c.domain, path: c.path })),
      quota, createdAt: new Date().toISOString(),
    };
    list = list.filter((x) => x.idx !== idx).concat([entry]);
    fs.writeFileSync(accFile, JSON.stringify(list, null, 2));
    mark('profile-exported', `cookies=${cookies.length} csrf=${R.csrf ? 'yes' : 'no'} quota=${JSON.stringify(quota)}`);
  }

  await page.screenshot({ path: `qr_${TAG}.png` }).catch(() => {});
} catch (e) {
  R.error = e.message;
  log('!!', e.message);
  await page.screenshot({ path: `qr_err_${TAG}.png` }).catch(() => {});
} finally {
  save();
  await ctx.close();
}