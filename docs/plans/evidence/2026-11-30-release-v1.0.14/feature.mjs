// NAS 功能验收：星算账号登录入口 + 权威余额显示（本次发布的全部用户可见变化）。
//
// 铁律：走真实浏览器事件（CDP Input 域），不调后端接口抄近路。
// 只断言「用户能看见、能点到、数字对」，不去改真实星算账号的数据。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from './cdp.mjs'
import { writeFile } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = process.env.NAS_BASE || 'http://192.168.2.4:9100'
const PASSWORD = process.env.NAS_PASSWORD
const SHOTS = process.env.SHOTS_DIR || '/tmp/nas-accept/shots'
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

async function clickText(text, { exact = false, scope = 'body' } = {}) {
  const box = await evaluate(page, `(() => {
    const t = ${JSON.stringify(text)};
    const root = document.querySelector(${JSON.stringify(scope)}) || document.body;
    const nodes = [...root.querySelectorAll('button, a, .ui-btn, .ui-tab, .ui-nav-item, .metric')];
    const el = nodes.find(n => {
      if (!n.offsetParent && getComputedStyle(n).position !== 'fixed') return false;
      const s = (n.textContent || '').trim();
      return ${exact ? 's === t' : 's.includes(t)'};
    });
    if (!el) return null;
    el.scrollIntoView({block:'center'});
    const r = el.getBoundingClientRect();
    return { x: r.x + r.width/2, y: r.y + r.height/2, text: (el.textContent||'').trim().slice(0,80) };
  })()`)
  if (!box) return null
  await clickAt(page, box.x, box.y)
  return box
}

/** 用真实键盘输入到当前获得焦点的元素。 */
async function typeInto(selector, text) {
  await clickSelector(page, selector)
  await typeText(page, text)
}

try {
  // ---- 登录 ----
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  await clickSelector(page, 'input[type=password]')
  await typeText(page, PASSWORD)
  const ok = await clickText('进入工作台')
  await sleep(3000)
  log('登录进入工作台', !!ok && !(await evaluate(page, `!!document.querySelector('input[type=password]')`)))
  await shot(page, `${SHOTS}/10-logged-in.png`)

  // ---- 模型接入页 ----
  await goto(page, `${BASE}/#/models`)
  await sleep(3000)
  const onPage = await evaluate(page, `location.hash`)
  log('打开模型接入页', String(onPage).includes('models'), String(onPage))
  await shot(page, `${SHOTS}/11-model-access.png`)

  // ---- 1. 星算账号登录入口默认出现（本次新增的入口本身）----
  const opened = await clickText('添加模型')
  await sleep(1500)
  const loginForm = await evaluate(page, `(() => {
    const dlg = document.querySelector('.el-dialog') || document;
    const t = dlg.innerText || '';
    return {
      hasEmail: !!dlg.querySelector('input[autocomplete=username]') ||
                /星算邮箱/.test(t),
      hasSteps: /账号登录/.test(t) && /自动填进三个工作槽位/.test(t),
      hasFallback: /改用粘贴 API Key/.test(t),
      hasSubmit: [...dlg.querySelectorAll('button')].some(b =>
        /登录并自动配置/.test(b.textContent || '')),
      snippet: (t.match(/[^\\n]{0,40}(星算|账号|槽位|密钥)[^\\n]{0,40}/g)||[]).slice(0,5),
    };
  })()`)
  log(
    '星算账号登录表单默认出现',
    loginForm.hasEmail && loginForm.hasSteps && loginForm.hasSubmit,
    JSON.stringify(loginForm.snippet)
  )
  log('提供粘贴密钥回退入口', loginForm.hasFallback)
  await shot(page, `${SHOTS}/12-xs-login-form.png`)

  // 关掉弹窗，进供应商管理看余额
  await clickText('关闭')
  await sleep(1200)
  await clickText('已导入模型')
  await sleep(800)
  const provBtn = await clickText('供应商管理')
  await sleep(2000)
  log('打开供应商管理', !!provBtn, provBtn?.text ?? '')

  // ---- 2. 余额：真实星算供应商，打真实中转站 ----
  const rows = await evaluate(page, `(() => {
    return [...document.querySelectorAll('.provider-row')].map(r => {
      const name = (r.querySelector('.provider-main b')?.textContent || '').trim();
      const metric = r.querySelector('.metric');
      return { name, metric: metric ? (metric.textContent||'').replace(/\\s+/g,' ').trim() : null,
               hasMetric: !!metric };
    });
  })()`)
  log('供应商卡片有余额指标', rows.some((r) => r.hasMetric), JSON.stringify(rows))
  await shot(page, `${SHOTS}/13-providers.png`)

  // 找到星算那一行，点它的余额
  const xsIndex = rows.findIndex((r) => /星算/.test(r.name))
  log('存在真实星算供应商', xsIndex >= 0, `index=${xsIndex} rows=${JSON.stringify(rows)}`)

  if (xsIndex >= 0) {
    const before = rows[xsIndex].metric
    const clicked = await evaluate(page, `(() => {
      const r = [...document.querySelectorAll('.provider-row')][${xsIndex}];
      const m = r && r.querySelector('.metric');
      if (!m) return null;
      m.scrollIntoView({block:'center'});
      const b = m.getBoundingClientRect();
      return { x: b.x + b.width/2, y: b.y + b.height/2 };
    })()`)
    if (clicked) await clickAt(page, clicked.x, clicked.y)
    // 真实上游要走网络，给足时间
    await sleep(18000)
    const after = await evaluate(page, `(() => {
      const r = [...document.querySelectorAll('.provider-row')][${xsIndex}];
      const m = r && r.querySelector('.metric');
      const flag = r && r.querySelector('.metric-flag');
      return {
        metric: m ? (m.textContent||'').replace(/\\s+/g,' ').trim() : null,
        title: m ? (m.getAttribute('title')||'') : '',
        flag: flag ? (flag.textContent||'').trim() : null,
        valueClass: r?.querySelector('.metric-value')?.className || '',
      };
    })()`)
    await shot(page, `${SHOTS}/14-balance-real.png`)

    // 成功：出现 ¥ 数字且没有「未取到」
    const gotNumber = /¥\s*-?\d/.test(after.metric || '')
    const isError = after.flag === '未取到'
    log(
      '点余额能拿到真实星算余额',
      gotNumber && !isError,
      `before=${JSON.stringify(before)} after=${JSON.stringify(after)}`
    )
    steps.push({
      step: 'balance_detail',
      ok: gotNumber && !isError,
      detail: JSON.stringify(after),
      raw_before: before,
      raw_after: after,
    })
  }

  // ---- 3. 工作分配页仍可用（回归）----
  await clickText('返回')
  await sleep(800)
  const assignTab = await clickText('工作分配')
  await sleep(2000)
  const assign = await evaluate(page, `(() => {
    const t = document.body.innerText;
    return {
      slots: ['文字分析','封面判类','视频理解'].filter(s => t.includes(s)),
      hasRestore: /恢复自动推荐/.test(t),
    };
  })()`)
  log('工作分配页三个槽位在场', assign.slots.length === 3, JSON.stringify(assign))
  await shot(page, `${SHOTS}/15-assignments.png`)
} catch (e) {
  log('脚本异常', false, String(e?.message || e))
}

await shot(page, `${SHOTS}/99-final.png`)
const cleanErrors = errors.filter(
  (e) => !/Manifest|demo\.example\.com|media\/avatars|favicon|ERR_CONNECTION_REFUSED|Failed to fetch|NetworkError/i.test(e)
)
log('无页面报错', cleanErrors.length === 0, cleanErrors.slice(0, 4).join(' | '))
await writeFile(
  `${SHOTS}/../feature-result.json`,
  JSON.stringify({ steps, errors: cleanErrors, rawErrors: errors.slice(0, 20) }, null, 2)
)
process.exit(0)
