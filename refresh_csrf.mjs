// refresh_csrf.mjs —— 轻量刷新所有账号的 csrf（只加载 chat 页抓 mbtc，不发消息）
//
// 为什么快：csrf(mbtc) 在页面建立 WebSocket 时就在 URL 里
//          不需要真的发一条消息，页面加载完就能抓到
//
// 用法:
//   node refresh_csrf.mjs              全部
//   node refresh_csrf.mjs 1,2,3        指定
//   node refresh_csrf.mjs --stale 4h   只刷超过 4 小时没刷的
import { chromium } from 'playwright';
import fs from 'node:fs';
import path from 'node:path';

const CHROME = process.env.USERPROFILE + '\\AppData\\Local\\ms-playwright\\chromium-1248\\chrome-win64\\chrome.exe';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const CONC = Number(process.env.CONC || 3);
const ACC_FILE = 'accounts.json';

function loadAccs() {
  return JSON.parse(fs.readFileSync(ACC_FILE, 'utf8').replace(/^\uFEFF/, ''));
}
function saveAccs(list) {
  list.sort((a, b) => a.idx - b.idx);
  fs.writeFileSync(ACC_FILE, JSON.stringify(list, null, 2));
}

async function refreshOne(acc) {
  const PROFILE = path.resolve(acc.profile);
  if (!fs.existsSync(PROFILE)) return { idx: acc.idx, ok: false, err: 'profile 缺失' };

  let wsUrl = '';
  const ctx = await chromium.launchPersistentContext(PROFILE, {
    headless: true,
    executablePath: CHROME,
    viewport: { width: 1200, height: 800 },
    locale: 'en-US',
    args: ['--disable-blink-features=AutomationControlled'],
  });
  const page = ctx.pages()[0] || (await ctx.newPage());
  page.on('websocket', (ws) => {
    if (/ChatBidirectionalStream/.test(ws.url()) && !wsUrl) wsUrl = ws.url();
  });

  try {
    await page.goto(`https://quick.aws.com/sn/account/${acc.accountId}/start/chat`, {
      waitUntil: 'domcontentloaded', timeout: 60000,
    });
    // 等 WS 建起来：新号首屏可能要 40-60 秒，中途点一下输入框催一下
    for (let i = 0; i < 120 && !wsUrl; i++) {
      await sleep(500);
      if (i > 0 && i % 8 === 0) {
        try {
          const ta = page.locator('textarea').first();
          if (await ta.count()) {
            await ta.click({ force: true, timeout: 1500 });
            await ta.fill('hi');
            await sleep(300);
            await page.keyboard.press('Enter');
          }
        } catch {}
      }
    }

    if (/signin\.aws|login/i.test(page.url())) {
      return { idx: acc.idx, ok: false, err: '会话失效，需重新登录' };
    }
    if (!wsUrl) return { idx: acc.idx, ok: false, err: '没抓到 WS' };

    const m = wsUrl.match(/mbtc=([^&]+)/);
    if (!m) return { idx: acc.idx, ok: false, err: 'WS 里没有 mbtc' };
    const csrf = decodeURIComponent(m[1]);

    // ★ 关键：qs-nonce / awsc-authTimer 是会话完全建立后才写的
    //   抓早了就会缺，导致重连 302。这里等它们出现。
    let cookies = await ctx.cookies();
    const need = ['qs-nonce', 'aws-ds-access-token', 'JSESSIONID'];
    for (let i = 0; i < 24; i++) {
      const names = new Set(cookies.map((c) => c.name));
      if (need.every((n) => names.has(n))) break;
      await sleep(1500);
      cookies = await ctx.cookies();
    }
    const names = new Set(cookies.map((c) => c.name));
    const missing = need.filter((n) => !names.has(n));
    if (missing.length) {
      return { idx: acc.idx, ok: false, err: '缺关键 cookie: ' + missing.join(',') };
    }

    return {
      idx: acc.idx, ok: true, csrf,
      cookies: cookies.map((c) => ({ name: c.name, value: c.value, domain: c.domain, path: c.path })),
      cookieNames: [...names],
    };
  } catch (e) {
    return { idx: acc.idx, ok: false, err: String(e.message).slice(0, 60) };
  } finally {
    await ctx.close().catch(() => {});
  }
}

async function pool(items, worker) {
  const out = [];
  const queue = [...items];
  await Promise.all(
    Array.from({ length: Math.min(CONC, queue.length) }, async () => {
      while (queue.length) {
        const it = queue.shift();
        const r = await worker(it);
        out.push(r);
        const tag = r.ok ? `✅ csrf=${r.csrf.slice(0, 12)}…` : `❌ ${r.err}`;
        console.log(`  [${r.idx}] ${tag}`);
      }
    })
  );
  return out;
}

const t0 = Date.now();
let list = loadAccs();
const args = process.argv.slice(2);
let targets = list;

if (args[0] === '--stale') {
  const hours = parseFloat(String(args[1] || '4').replace('h', ''));
  const cut = Date.now() - hours * 3600 * 1000;
  targets = list.filter((a) => {
    const ts = a.csrfAt ? new Date(a.csrfAt).getTime() : 0;
    return ts < cut;
  });
  console.log(`--stale ${hours}h: 需要刷新 ${targets.length}/${list.length}`);
} else if (args[0]) {
  const ids = new Set(args[0].split(',').map(Number));
  targets = list.filter((a) => ids.has(a.idx));
}

console.log(`刷新 ${targets.length} 个账号，并发 ${CONC}`);

const results = await pool(targets, refreshOne);

const map = new Map(list.map((a) => [a.idx, a]));
let okN = 0, failN = 0;
for (const r of results) {
  const a = map.get(r.idx);
  if (!a) continue;
  if (r.ok) {
    a.csrf = r.csrf;
    a.cookies = r.cookies;
    a.csrfAt = new Date().toISOString();
    delete a.csrfErr;          // 成功了就清掉上次的失败标记
    okN++;
  } else {
    a.csrfErr = r.err;
    failN++;
  }
}
list = [...map.values()];
saveAccs(list);

const secs = ((Date.now() - t0) / 1000).toFixed(0);
console.log(`\n完成: 成功 ${okN} / 失败 ${failN} | 耗时 ${secs}s`);
console.log(`accounts.json 现有 ${list.length} 个号`);
const failing = list.filter((a) => a.csrfErr);
if (failing.length) {
  console.log(`\n需要人工处理（${failing.length}）:`);
  failing.slice(0, 20).forEach((a) => console.log(`  idx=${a.idx} ${a.email} → ${a.csrfErr}`));
}