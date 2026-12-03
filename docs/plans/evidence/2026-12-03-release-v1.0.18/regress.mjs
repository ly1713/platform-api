// 升级后回归：每个路由真渲染、无 5xx、关键 API 仍鉴权。
// 目的不是重新验功能，而是确认这次升级没把别的页面弄坏。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from '../2026-12-02-release-v1.0.15/cdp.mjs'
import { writeFile } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = process.env.NAS_BASE || 'http://192.168.2.4:9100'
const PASSWORD = process.env.NAS_PASSWORD
const SHOTS = process.env.SHOTS_DIR || '/tmp/nas18/shots'
const steps = []
const errors = []
const fiveHundreds = []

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
    fiveHundreds.push(`HTTP ${m.params.response.status} ${m.params.response.url}`)
  }
})

async function clickText(text, { exact = false } = {}) {
  const box = await evaluate(page, `(() => {
    const t = ${JSON.stringify(text)};
    const nodes = [...document.querySelectorAll('button, a, .ui-btn, .ui-tab, .ui-nav-item')];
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
  // 未登录访问受保护接口必须 401（版本接口公开是有意设计，不在此列）。
  // 顺序很重要：**必须在登录之前**跑，否则浏览器带着刚拿到的会话 cookie，
  // 同一个请求会返回 200，把「鉴权正常」误报成「鉴权失效」。
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  const anon = await evaluate(page, `(async () => {
    const r = await fetch('/api/assets?limit=1', { credentials: 'omit' });
    return r.status;
  })()`)
  log('未带会话访问 /api/assets 返回 401', anon === 401, `status=${anon}`)

  // 登录
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  await clickSelector(page, 'input[type=password]')
  await typeText(page, PASSWORD)
  await clickText('进入工作台')
  await sleep(3500)
  log('登录进入工作台', !(await evaluate(page, `!!document.querySelector('input[type=password]')`)))

  const routes = [
    ['overview', '总览'],
    ['accounts', '账号'],
    ['crawl', '关键词采集'],
    ['assets', '素材'],
    ['followed-creators', '关注'],
    ['pipeline', '流水线'],
    ['models', '模型'],
    ['ai', 'AI 接入'],
    ['system', '系统'],
  ]
  for (const [hash, label] of routes) {
    const before = errors.length
    await goto(page, `${BASE}/#/${hash}`)
    await sleep(2500)
    const state = await evaluate(page, `(() => {
      const main = document.querySelector('main, .page, #app');
      const text = (main ? main.innerText : document.body.innerText) || '';
      return {
        hash: location.hash,
        len: text.trim().length,
        empty: /加载失败|出错了|页面不存在/.test(text),
        head: text.trim().split('\\n').slice(0, 4).join(' / ').slice(0, 90),
      };
    })()`)
    log(`路由 ${hash} 渲染`, state.len > 40 && !state.empty, `${state.hash} len=${state.len} ${state.head}`)
    if (errors.length > before) {
      log(`路由 ${hash} 无新报错`, false, errors.slice(before, before + 2).join(' | '))
    }
  }

  // 素材库读到真实存量
  await goto(page, `${BASE}/#/assets`)
  await sleep(3500)
  const assets = await evaluate(page, `(() => {
    const t = document.body.innerText;
    const m = t.match(/(\\d[\\d,]*)\\s*(条|个)/);
    return { count: m ? m[1] : null, snippet: t.slice(0, 200) };
  })()`)
  log('素材库读到存量', !!assets.count, JSON.stringify(assets.count))

  // worker 心跳（API 起不等于 worker 在跑）
  const diag = await evaluate(page, `(async () => {
    const r = await fetch('/api/system/diagnostics');
    if (!r.ok) return { status: r.status };
    const d = await r.json();
    const flat = JSON.stringify(d);
    const keys = (flat.match(/[^"]*heartbeat[^"]*/g) || []).slice(0, 3);
    const queues = (flat.match(/[^"]*queued[^"]*/g) || []).slice(0, 3);
    return { status: r.status, heartbeatKeys: keys, queuedKeys: queues };
  })()`)
  log('诊断接口可读', diag.status === 200, JSON.stringify(diag).slice(0, 300))

  // 本次新增的公开能力接口：升级后仍需匿名可读，且内容不能是空壳
  const caps = await evaluate(page, `(async () => {
    const r = await fetch('/api/system/capabilities', { credentials: 'omit' });
    let b = null;
    try { b = await r.json(); } catch (e) { b = { parse_error: String(e) }; }
    return { status: r.status, n: (b?.capabilities || []).length, keys: (b?.capabilities || []).map(c => c.key) };
  })()`)
  log('能力探测接口可读（本次新增）', caps.status === 200 && caps.n > 0, JSON.stringify(caps))

  await shot(page, `${SHOTS}/20-regress-final.png`)
} catch (e) {
  log('脚本异常', false, String(e?.message || e))
}

// 脚本自己故意发的未登录探测会产生一条 401，那是断言通过的结果而不是缺陷；
// 升级期间服务重启的断连同理。
const cleanErrors = errors.filter(
  (e) => !/Manifest|demo\.example\.com|media\/avatars|favicon|ERR_CONNECTION_REFUSED|Failed to fetch|NetworkError|status of 401/i.test(e)
)
log('无 5xx', fiveHundreds.length === 0, fiveHundreds.slice(0, 4).join(' | '))
log('无页面报错', cleanErrors.length === 0, cleanErrors.slice(0, 4).join(' | '))
await shot(page, `${SHOTS}/21-regress-final.png`)
await writeFile(
  `${SHOTS}/../regress-result.json`,
  JSON.stringify({ steps, errors: cleanErrors, fiveHundreds }, null, 2)
)
process.exit(0)
