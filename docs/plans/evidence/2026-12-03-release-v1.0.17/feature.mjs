// NAS 上验 v1.0.17 新增的三处 UI：立即注册 / 余额显示 / 充值入口。
// 走用户路径：真登录 → 真点导航 → 真鼠标事件，不调 el.click()。
//
// 说明：NAS 上那把星算密钥是失效的（v1.0.14/15 两次实测都是 401），
// 所以余额显示的是一个对象——「未取到」旗标 + 完整上游报错。
// 这里断言的是**这一版新增的东西是否在场且指向正确**：
//   1. 「立即注册」按钮存在且指向星算注册页
//   2. 星算供应商的余额指标在场（数字或明确的「未取到」，不能是空白）
//   3. 「充值」按钮存在且指向星算钱包页（页顶账号条 + 供应商弹窗两处）
// 余额能不能真的取到，本地隔离实例上用真实账号已经验过（real-account/）。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from '../2026-12-02-release-v1.0.15/cdp.mjs'
import { writeFile } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = process.env.NAS_BASE || 'http://192.168.2.4:9100'
const PASSWORD = process.env.NAS_PASSWORD
const SHOTS = process.env.SHOTS_DIR || '/tmp/nas17/shots'
const steps = []
const errors = []

function log(name, ok, detail) {
  steps.push({ step: name, ok, detail: detail ?? '' })
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  ' + detail : ''}`)
}

if (!PASSWORD) {
  console.error('缺少 NAS_PASSWORD')
  process.exit(2)
}

await launch()
const page = await newPage()
page.ws.on('message', (raw) => {
  const m = JSON.parse(raw.toString())
  if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') errors.push(m.params.entry.text)
  if (m.method === 'Runtime.exceptionThrown') errors.push(m.params.exceptionDetails?.text || 'exception')
  if (m.method === 'Network.responseReceived' && m.params.response.status >= 500) {
    errors.push(`HTTP ${m.params.response.status} ${m.params.response.url}`)
  }
})

async function clickText(text, { exact = false, scope = '' } = {}) {
  const box = await evaluate(page, `(() => {
    const t = ${JSON.stringify(text)};
    const root = ${JSON.stringify(scope)} ? document.querySelector(${JSON.stringify(scope)}) : document;
    const nodes = [...(root?.querySelectorAll('button, a, .ui-btn, .ui-tab, .ui-nav-item') || [])];
    const el = nodes.find(n => {
      if (!n.offsetParent && getComputedStyle(n).position !== 'fixed') return false;
      const s = (n.textContent || '').trim();
      return ${exact ? 's === t' : 's.includes(t)'};
    });
    if (!el) return null;
    el.scrollIntoView({block:'center'});
    const r = el.getBoundingClientRect();
    return { x: r.x + r.width/2, y: r.y + r.height/2, text: (el.textContent||'').trim().slice(0,60) };
  })()`)
  if (!box) return null
  await clickAt(page, box.x, box.y)
  return box
}

try {
  // 1. 真登录
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  await clickSelector(page, 'input[type=password]')
  await typeText(page, PASSWORD)
  await clickText('进入工作台')
  await sleep(3000)
  const loggedIn = !(await evaluate(page, `!!document.querySelector('input[type=password]')`))
  log('登录进入工作台', loggedIn, await evaluate(page, 'location.hash'))
  await shot(page, `${SHOTS}/01-login.png`)

  // 2. 进模型接入页
  await goto(page, `${BASE}/#/models`)
  await sleep(3000)

  // 3. 「立即注册」必须在场并指向星算注册页
  const reg = await evaluate(page, `(() => {
    const a = [...document.querySelectorAll('.xs-connect a')].find(x => (x.textContent||'').includes('立即注册'));
    return a ? { href: a.href, target: a.target, visible: !!a.offsetParent, text: (a.textContent||'').trim() } : null;
  })()`)
  log('页顶有「立即注册」并指向星算注册页',
    !!reg && /xsai5\.xyz\/register/.test(reg.href) && reg.target === '_blank' && reg.visible,
    JSON.stringify(reg))
  await shot(page, `${SHOTS}/02-register-button.png`)

  // 4. 已接入过：账号条出现（不先看空登录表单）
  const bar = await evaluate(page, `(() => {
    const b = document.querySelector('.xs-account');
    const val = b?.querySelector('.xs-account-money .value');
    return b ? {
      text: (b.innerText||'').replace(/\\s+/g,' ').trim(),
      balance: val?.textContent?.trim() || '',
      // 完整上游报错挂在 title 上：余额取不到时必须能追到原因，不能只显示一个破折号。
      errorTitle: val?.getAttribute('title') || '',
      flag: b.querySelector('.metric-flag')?.textContent?.trim() || '',
      formOpen: !!document.querySelector('.xs-connect-form'),
    } : null;
  })()`)
  log('已接入的星算账号显示账号条（余额区在场）', !!bar && !!bar.balance, JSON.stringify(bar))

  // 5. 余额要么是真数字，要么是明确的「未取到」+ 可追的原因——不能是空白破折号了事。
  // fmtBalance 在没取到时返回裸「—」（没有 ¥ 前缀，因为那不是金额，是"没有数"）。
  const realNumber = !!bar && /^¥\d+(\.\d+)?$/.test(bar.balance)
  const explainedMissing = !!bar && bar.balance === '—' && bar.flag === '未取到' && bar.errorTitle.length > 0
  log('余额指标给出明确结果（真数字，或「未取到」+ 可追的报错）', realNumber || explainedMissing,
    JSON.stringify({ balance: bar?.balance, flag: bar?.flag, errorTitle: (bar?.errorTitle || '').slice(0, 160) }))

  // 6. 页顶账号条的「充值」指向星算钱包页
  const recharge = await evaluate(page, `(() => {
    const a = [...document.querySelectorAll('.xs-account a')].find(x => (x.textContent||'').includes('充值'));
    return a ? { href: a.href, target: a.target } : null;
  })()`)
  log('余额旁边有「充值」直达星算钱包页',
    !!recharge && recharge.href === 'https://xsai5.xyz/wallet.html' && recharge.target === '_blank',
    JSON.stringify(recharge))
  await shot(page, `${SHOTS}/03-balance-recharge.png`)

  // 7. 供应商管理弹窗里的星算卡片有「充值」，而且它必须和余额/延迟同一排，
  //    右侧操作区必须回到单行。v1.0.16 发布时充值错放在操作区，多出来的第 6 个按钮
  //    被挤到单独一行（NAS 截图 shots/04-provider-dialog.png 拍到过）。本版把它挪到
  //    指标行。判据不靠肉眼看截图，直接量坐标：三块 top 必须相等，操作区只能有一行。
  await clickText('供应商管理', { exact: true })
  await sleep(1500)
  const dlg = await evaluate(page, `(() => {
    const rows = [...document.querySelectorAll('.el-dialog .provider-row')];
    return rows.map(r => {
      const metrics = [...r.querySelectorAll('.provider-metrics > *')].map(el => {
        const rc = el.getBoundingClientRect();
        return { label: (el.querySelector('.metric-label')?.textContent||'').trim(), top: Math.round(rc.top) };
      });
      const acts = [...r.querySelectorAll('.provider-actions > *')].map(el => Math.round(el.getBoundingClientRect().top));
      const link = r.querySelector('.provider-metrics a.metric-link');
      return {
        name: r.querySelector('b')?.textContent?.trim() || '',
        metrics,
        metricTops: [...new Set(metrics.map(m => m.top))],
        actionRows: [...new Set(acts)].length,
        recharge: link ? { href: link.href, target: link.target, inMetrics: true } : null,
        rechargeInActions: !!r.querySelector('.provider-actions a[href*="wallet"]'),
      };
    });
  })()`)
  const xs = dlg.find((r) => r.name.includes('星算')) || null
  log('供应商弹窗里星算卡片有「充值」直达钱包页',
    !!xs && xs.recharge?.href === 'https://xsai5.xyz/wallet.html' && xs.recharge.target === '_blank',
    JSON.stringify({ rows: dlg.length, xingsuan: xs && { name: xs.name, recharge: xs.recharge } }))
  log('「充值」与余额/延迟在同一排（指标行 top 全等）',
    !!xs && xs.metricTops.length === 1 && xs.metrics.some(m => m.label === '充值'),
    JSON.stringify({ metrics: xs?.metrics, metricTops: xs?.metricTops }))
  log('右侧操作区回到单行（充值已不在操作区）',
    !!xs && xs.actionRows === 1 && xs.rechargeInActions === false,
    JSON.stringify({ actionRows: xs?.actionRows, rechargeInActions: xs?.rechargeInActions }))
  await shot(page, `${SHOTS}/04-provider-dialog.png`)

  // 8. 登录表单默认收起，点「换账号或重新登录」能展开
  await page.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await sleep(800)
  const closedByDefault = await evaluate(page, `!document.querySelector('.xs-connect-form')`)
  log('已接入时登录表单默认收起', closedByDefault, JSON.stringify({ formOpen: !closedByDefault }))
  const reopen = await clickText('换账号或重新登录', { exact: true, scope: '.xs-connect' })
  await sleep(1000)
  const reopened = await evaluate(page, `(() => ({
    formOpen: !!document.querySelector('.xs-connect-form'),
    focused: document.activeElement?.getAttribute?.('placeholder') || '',
  }))()`)
  log('「换账号或重新登录」能展开表单并聚焦邮箱框',
    !!reopen && reopened.formOpen && reopened.focused.includes('邮箱'), JSON.stringify(reopened))
  await shot(page, `${SHOTS}/05-form-reopened.png`)

  // 9. 窄屏不溢出
  await page.send('Emulation.setDeviceMetricsOverride', { width: 420, height: 900, deviceScaleFactor: 1, mobile: false })
  await sleep(900)
  const narrow = await evaluate(page, `(() => {
    const bad = [...document.querySelectorAll('.xs-connect *, .xs-account *')].filter(el => {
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

await shot(page, `${SHOTS}/99-final.png`)
const cleanErrors = errors.filter(
  (e) => !/Manifest|demo\.example\.com|media\/avatars|favicon|ERR_CONNECTION_REFUSED|ERR_CONNECTION_RESET|ERR_INCOMPLETE_CHUNKED_ENCODING|Failed to fetch|NetworkError|401|Failed to load resource/i.test(e)
)
log('无页面报错', cleanErrors.length === 0, cleanErrors.slice(0, 4).join(' | '))
await writeFile(`${SHOTS}/../feature-result.json`, JSON.stringify({ steps, errors: cleanErrors, rawErrors: errors.slice(0, 20) }, null, 2))
process.exit(0)
