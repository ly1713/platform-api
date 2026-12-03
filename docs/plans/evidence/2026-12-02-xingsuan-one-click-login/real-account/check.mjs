// 真实星算账号 + 真实浏览器：验证「一键启用 → 余额显示 → 充值按钮 → 立即注册」。
// 全部用 CDP Input 域的真实鼠标/键盘事件，不调 el.click()。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from '/www/wwwroot/xsai-workbench/platform-api/docs/plans/evidence/2026-12-02-release-v1.0.15/cdp.mjs'
import { mkdir, writeFile } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = 'http://127.0.0.1:9188'
const SHOTS = '/tmp/xsreal/shots'
const EMAIL = process.env.XS_EMAIL || ''
const PASSWORD = process.env.XS_PASSWORD || ''
const steps = []
const errors = []
await mkdir(SHOTS, { recursive: true })

function log(name, ok, detail) {
  steps.push({ step: name, ok, detail: detail ?? '' })
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  ' + detail : ''}`)
}

await launch()
const page = await newPage()
page.ws.on('message', (raw) => {
  const m = JSON.parse(raw.toString())
  if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') errors.push(m.params.entry.text)
  if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails?.text || 'exception')
})

async function clickText(text, { exact = false, scope = '' } = {}) {
  const box = await evaluate(page, `(() => {
    const t = ${JSON.stringify(text)};
    const root = ${JSON.stringify(scope)} ? document.querySelector(${JSON.stringify(scope)}) : document;
    const nodes = [...(root?.querySelectorAll('button, a, .ui-btn') || [])];
    const el = nodes.find(n => {
      if (!n.offsetParent && getComputedStyle(n).position !== 'fixed') return false;
      if (n.disabled) return false;
      const s = (n.textContent || '').trim();
      return ${exact ? 's === t' : 's.includes(t)'};
    });
    if (!el) return null;
    el.scrollIntoView({block:'center'});
    const r = el.getBoundingClientRect();
    return { x: r.x + r.width/2, y: r.y + r.height/2, text: (el.textContent||'').trim().slice(0,60), href: el.href || '' };
  })()`)
  if (!box) return null
  await clickAt(page, box.x, box.y)
  return box
}

try {
  await goto(page, `${BASE}/#/login`)
  const tok = await evaluate(page, `(async () => {
    // 全新库要先 setup 设密码，之后才是 login。
    let d = {};
    try {
      const r = await fetch('/api/auth/setup', { method:'POST', headers:{'content-type':'application/json'},
        body: JSON.stringify({ password: 'uitest123' }) });
      d = await r.json().catch(() => ({}));
    } catch {}
    if (!d.token) {
      const r = await fetch('/api/auth/login', { method:'POST', headers:{'content-type':'application/json'},
        body: JSON.stringify({ password: 'uitest123' }) });
      d = await r.json().catch(() => ({}));
    }
    return d.token || '';
  })()`)
  await evaluate(page, `localStorage.setItem('token', ${JSON.stringify(tok)})`)
  await goto(page, `${BASE}/#/models`)
  await sleep(2500)
  await shot(page, `${SHOTS}/01-before-login.png`)

  // 1) 立即注册按钮：没有星算账号的人第一步要能直接注册
  const reg = await evaluate(page, `(() => {
    const panel = document.querySelector('.xs-connect');
    const a = [...(panel?.querySelectorAll('a') || [])].find(x => (x.textContent||'').includes('立即注册'));
    return a ? { href: a.href, target: a.target, text: (a.textContent||'').trim() } : null;
  })()`)
  log('面板上有「立即注册」并指向星算注册页', !!reg && /xsai5\.xyz\/register/.test(reg.href) && reg.target === '_blank', JSON.stringify(reg))

  // 2) 登录前不该显示充值/余额块（还没接入账号）
  const beforeLogin = await evaluate(page, `(() => ({
    hasAccountBar: !!document.querySelector('.xs-account'),
    formOpen: !!document.querySelector('.xs-connect-form'),
  }))()`)
  log('未接入时不显示余额/充值块，登录表单直接展开',
    !beforeLogin.hasAccountBar && beforeLogin.formOpen, JSON.stringify(beforeLogin))

  // 3) 真键盘输入真实账号并提交
  await clickSelector(page, '#xs-account-email input, input#xs-account-email, #xs-account-email')
  await typeText(page, EMAIL)
  await clickSelector(page, '#xs-account-password input, input#xs-account-password, #xs-account-password')
  await typeText(page, PASSWORD)
  await shot(page, `${SHOTS}/02-filled.png`)

  const loginCall = new Promise((resolve) => {
    page.ws.on('message', (raw) => {
      const m = JSON.parse(raw.toString())
      if (m.method === 'Network.requestWillBeSent' && /xingsuan\/login/.test(m.params.request?.url || '')) {
        resolve({ url: m.params.request.url, method: m.params.request.method })
      }
    })
  })
  await clickText('一键启用', { exact: true, scope: '.xs-connect' })
  const call = await Promise.race([loginCall, sleep(30000).then(() => null)])
  log('提交真的发到 /api/model-access/xingsuan/login', call?.method === 'POST', JSON.stringify(call))

  // 等终态：成功会收起表单并出现账号条；失败会给出带 err 的文案
  let state = null
  for (let i = 0; i < 90; i++) {
    await sleep(2000)
    state = await evaluate(page, `(() => {
      const bar = document.querySelector('.xs-account');
      const msg = document.querySelector('.xs-connect-msg');
      return {
        hasBar: !!bar,
        barText: bar?.innerText?.replace(/\\s+/g, ' ').trim() || '',
        balance: bar?.querySelector('.xs-account-money .value')?.textContent?.trim() || '',
        balanceFlag: bar?.querySelector('.metric-flag')?.textContent?.trim() || '',
        msg: msg?.textContent?.trim() || '',
        isErr: msg?.classList.contains('err') || false,
        busy: (document.querySelector('.xs-submit')?.textContent || '').includes('登录中'),
        formOpen: !!document.querySelector('.xs-connect-form'),
      };
    })()`)
    if (state.hasBar || (state.msg && !state.busy)) break
  }
  log('真实账号登录成功，页面出现账号条', state.hasBar, JSON.stringify(state))
  await shot(page, `${SHOTS}/03-after-login.png`)

  // 4) 余额必须是真的数字（不是「—」也不是「未取到」）
  const realBalance = /^¥\d+(\.\d+)?$/.test(state.balance) && !/[—]/.test(state.balance)
  log('余额显示真实数字（不是占位符）', realBalance, JSON.stringify({ balance: state.balance, flag: state.balanceFlag }))

  // 5) 充值按钮指向星算钱包页
  const recharge = await evaluate(page, `(() => {
    const bar = document.querySelector('.xs-account');
    const a = [...(bar?.querySelectorAll('a') || [])].find(x => (x.textContent||'').includes('充值'));
    return a ? { href: a.href, target: a.target } : null;
  })()`)
  log('余额旁边有「充值」并直达星算充值页',
    !!recharge && recharge.href === 'https://xsai5.xyz/wallet.html' && recharge.target === '_blank',
    JSON.stringify(recharge))

  // 6) 登录后表单收起，但能再次展开
  log('接入后登录表单收起（先看余额，不被表单占版面）', !state.formOpen, JSON.stringify({ formOpen: state.formOpen }))
  const reopen = await clickText('换账号或重新登录', { exact: true, scope: '.xs-connect' })
  await sleep(900)
  const reopened = await evaluate(page, `(() => ({
    formOpen: !!document.querySelector('.xs-connect-form'),
    focused: document.activeElement?.getAttribute?.('placeholder') || '',
  }))()`)
  log('「换账号或重新登录」能展开表单并把焦点送回邮箱框',
    !!reopen && reopened.formOpen && reopened.focused.includes('邮箱'), JSON.stringify({ reopen, ...reopened }))
  await shot(page, `${SHOTS}/04-form-reopened.png`)

  // 7) 模型真的导入了
  await goto(page, `${BASE}/#/models`)
  await sleep(2500)
  const models = await evaluate(page, `(() => ({
    rows: document.querySelectorAll('.ui-table tbody tr.clickable').length,
    text: (document.querySelector('.ui-bar')?.innerText || '').replace(/\\s+/g,' ').trim(),
  }))()`)
  log('账号下的模型真的导入了', models.rows > 10, JSON.stringify(models))
  await shot(page, `${SHOTS}/05-models.png`)

  // 7b) 供应商管理弹窗里的星算卡片也要有充值入口（用户是余额不够才来这里的）
  await clickText('供应商管理', { exact: true })
  await sleep(1200)
  const dlgRecharge = await evaluate(page, `(() => {
    const rows = [...document.querySelectorAll('.el-dialog .provider-row')];
    const hit = rows.map(r => ({
      name: r.querySelector('b')?.textContent?.trim() || '',
      recharge: [...r.querySelectorAll('.provider-actions a')]
        .filter(a => (a.textContent||'').includes('充值'))
        .map(a => ({ href: a.href, target: a.target }))[0] || null,
    }));
    return { rows: hit };
  })()`)
  const xs = dlgRecharge.rows.find((r) => r.name.includes('星算')) || null
  log('供应商弹窗里星算卡片有「充值」直达钱包页',
    !!xs && xs.recharge?.href === 'https://xsai5.xyz/wallet.html' && xs.recharge.target === '_blank',
    JSON.stringify(dlgRecharge))
  await shot(page, `${SHOTS}/07-provider-dialog.png`)
  await page.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await sleep(700)

  // 8) 窄屏不溢出
  await page.send('Emulation.setDeviceMetricsOverride', { width: 420, height: 900, deviceScaleFactor: 1, mobile: false })
  await sleep(800)
  const narrow = await evaluate(page, `(() => {
    const p = document.querySelector('.xs-connect');
    const bar = document.querySelector('.xs-account');
    const bad = [...(document.querySelectorAll('.xs-connect *, .xs-account *'))].filter(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && (r.right > window.innerWidth + 1 || r.left < -1);
    }).length;
    return { overflows: bad, scrollW: document.documentElement.scrollWidth, vw: window.innerWidth };
  })()`)
  log('窄屏（420px）不横向溢出', narrow.overflows === 0 && narrow.scrollW <= narrow.vw + 1, JSON.stringify(narrow))
  await shot(page, `${SHOTS}/06-narrow.png`)
  await page.send('Emulation.clearDeviceMetricsOverride', {})
} catch (e) {
  log('脚本异常', false, String(e?.message || e))
}

const cleanErrors = errors.filter((e) => !/favicon|Manifest|401|Failed to load resource/i.test(e))
log('无页面报错', cleanErrors.length === 0, cleanErrors.slice(0, 3).join(' | '))
await writeFile('/tmp/xsreal/result.json', JSON.stringify({ steps, errors: cleanErrors }, null, 2))
process.exit(0)
