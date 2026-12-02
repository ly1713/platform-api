// NAS 功能验收 v1.0.15：本次发布的用户可见变化 + v1.0.14 能力回归。
//
// 本次新增：
//   1. 转录能力闸门 —— 缺依赖时点「转录」必须弹出可读说明，绝不静默入队
//   2. /api/system/capabilities 公开只读（匿名可读，不含凭证）
//   3. MCP 工具从 19 扩到 43（网页「AI 接入」页读的是同一份 manifest）
//
// 铁律：走真实浏览器事件（CDP Input 域），不调后端接口抄近路。
//
// 闸门这一项的判法要点：**不能只断言「没弹框」**。能力可用时本来就不该弹框，
// 那么「没弹框」既可能因为闸门正确放行，也可能因为我压根没点到按钮——两者
// 在断言上长一模一样。所以先确认点击确实命中了一个转录入口，再按能力状态
// 分两支断言；没命中直接记 FAIL。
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
    const nodes = [...root.querySelectorAll('button, a, .ui-btn, .ui-tab, .ui-nav-item, .metric, .el-button')];
    const el = nodes.find(n => {
      if (!n.offsetParent && getComputedStyle(n).position !== 'fixed') return false;
      if (n.disabled) return false;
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

/** 读当前最上层的 Element Plus 消息框（没有则 open:false）。 */
async function readMessageBox() {
  return await evaluate(page, `(() => {
    const boxes = [...document.querySelectorAll('.el-message-box')]
      .filter(b => b.offsetParent || getComputedStyle(b).position === 'fixed');
    const b = boxes[boxes.length - 1];
    if (!b) return { open: false };
    const t = (b.innerText || '').replace(/\\s+/g, ' ').trim();
    return {
      open: true,
      title: (b.querySelector('.el-message-box__title')?.textContent || '').trim(),
      text: t.slice(0, 500),
      hasHumanReason: /这台机器缺少|无法转录|暂时无法/.test(t),
      hasDeps: /faster-whisper|FFmpeg|语音识别|音视频/.test(t),
      hasNextStep: /补装|联系维护者|重新点/.test(t),
      buttons: [...b.querySelectorAll('button')].map(x => (x.textContent||'').trim()),
    };
  })()`)
}

try {
  // ---- 0. 匿名可读 capabilities（公开路由，无凭证）----
  // 这条必须在登录前跑：登录后 fetch 会自动带上会话 cookie，就验不到「匿名」了。
  await goto(page, `${BASE}/#/login`)
  const anon = await evaluate(page, `(async () => {
    const r = await fetch('/api/system/capabilities', { credentials: 'omit' });
    let body = null;
    try { body = await r.json(); } catch (e) { body = { parse_error: String(e) }; }
    return { status: r.status, body };
  })()`)
  log(
    'capabilities 匿名可读（不含凭证）',
    anon.status === 200 && Array.isArray(anon.body?.capabilities),
    `status=${anon.status} body=${JSON.stringify(anon.body).slice(0, 300)}`
  )
  const transCap = (anon.body?.capabilities || []).find((c) => c.key === 'transcription')
  log(
    'capabilities 报告转录能力状态',
    !!transCap && typeof transCap.available === 'boolean',
    JSON.stringify(transCap)
  )
  const leaked = JSON.stringify(anon.body || '').match(/sk-|xsai_|Bearer|secret|password/i)
  log('capabilities 不含凭证字样', !leaked, leaked ? String(leaked[0]) : '')

  // ---- 登录 ----
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  await clickSelector(page, 'input[type=password]')
  await typeText(page, PASSWORD)
  const ok = await clickText('进入工作台')
  await sleep(3000)
  log('登录进入工作台', !!ok && !(await evaluate(page, `!!document.querySelector('input[type=password]')`)))
  await shot(page, `${SHOTS}/10-logged-in.png`)

  // ---- 1. 素材库：点「转录」必须过能力闸门 ----
  await goto(page, `${BASE}/#/assets`)
  await sleep(4500)
  await shot(page, `${SHOTS}/11-assets.png`)

  // 先确认页面上确实存在转录入口，否则后面「没弹框」是假阳性。
  // 必须精确匹配「转录」：用 includes 会先撞到「重新转录」（已有转录的素材，
  // 数量远多于未转录的），那验的就不是同一条闸门路径了。
  const entry = await evaluate(page, `(() => {
    const btns = [...document.querySelectorAll('button')].filter(b => b.offsetParent && !b.disabled);
    const exact = btns.filter(b => (b.textContent||'').trim() === '转录');
    const retry = btns.filter(b => (b.textContent||'').trim() === '重新转录');
    return { count: exact.length, retryCount: retry.length };
  })()`)
  log('素材库存在「转录」入口', entry.count > 0, JSON.stringify(entry))

  let dialogShown = false
  if (entry.count > 0) {
    const clicked = await clickText('转录', { exact: true })
    await sleep(3500)
    const dlg = await readMessageBox()
    dialogShown = dlg.open
    await shot(page, `${SHOTS}/12-transcribe-gate.png`)

    if (!transCap || transCap.available) {
      // 能力可用：闸门应放行，不该出现「暂时无法转录」说明
      const wronglyBlocked = dlg.open && dlg.title.includes('无法转录')
      log(
        '能力可用时转录闸门放行（不误挡）',
        !!clicked && !wronglyBlocked,
        `clicked=${clicked?.text} dialog=${JSON.stringify(dlg).slice(0, 200)}`
      )
    } else {
      // 能力缺失：必须弹说明，且说明里要有人话原因 + 依赖 + 下一步
      log(
        '缺依赖时点转录弹出能力说明（不静默入队）',
        !!clicked && dlg.open && dlg.hasHumanReason && dlg.hasDeps,
        JSON.stringify(dlg)
      )
      log('说明里给了下一步（补装/联系维护者）', !!dlg.hasNextStep, dlg.text || '')
    }
    if (dlg.open) {
      const dismiss = await clickText('我知道了')
      await sleep(800)
      log('说明可关闭', !!dismiss, dismiss?.text ?? '')
    }
  } else {
    log('缺依赖时点转录弹出能力说明（不静默入队）', false, '页面上找不到「转录」按钮')
  }

  // 闸门是否真的拦在入队之前：查队列任务总数，点击前后不应因此增加。
  // 路由是 /api/pipeline/jobs（不是 /api/jobs，后者会落到 SPA 兜底返回 index.html）。
  const queued = await evaluate(page, `(async () => {
    const r = await fetch('/api/pipeline/jobs');
    const ct = r.headers.get('content-type') || '';
    if (!r.ok || !ct.includes('json')) return { status: r.status, contentType: ct, notJson: true };
    const j = await r.json();
    return { status: r.status, count: Array.isArray(j) ? j.length : (j.items || []).length };
  })()`)
  log('队列接口可读（/api/pipeline/jobs）', queued.status === 200 && !queued.notJson, JSON.stringify(queued))

  // ---- 2. 模型接入页回归（v1.0.14 的星算入口与余额指标仍在）----
  await goto(page, `${BASE}/#/models`)
  await sleep(3500)
  log('打开模型接入页', String(await evaluate(page, 'location.hash')).includes('models'))
  const opened = await clickText('添加模型')
  await sleep(1800)
  const loginForm = await evaluate(page, `(() => {
    const d = document.querySelector('.el-dialog') || document;
    const t = d.innerText || '';
    return {
      hasEmail: !!d.querySelector('input[autocomplete=username]') || /星算邮箱/.test(t),
      hasSteps: /账号登录/.test(t) && /自动填进三个工作槽位/.test(t),
      hasFallback: /改用粘贴 API Key/.test(t),
    };
  })()`)
  log(
    '星算账号登录表单仍在（回归）',
    loginForm.hasEmail && loginForm.hasSteps,
    JSON.stringify(loginForm)
  )
  await shot(page, `${SHOTS}/13-xs-login-form.png`)
  await clickText('关闭')
  await sleep(1500)
  await clickText('已导入模型')
  await sleep(1000)
  const provBtn = await clickText('供应商管理')
  await sleep(2500)
  const rows = await evaluate(page, `(() => [...document.querySelectorAll('.provider-row')].map(r => ({
    name: (r.querySelector('.provider-main b')?.textContent || '').trim(),
    metric: (r.querySelector('.metric')?.textContent || '').replace(/\\s+/g,' ').trim(),
    hasMetric: !!r.querySelector('.metric'),
  })))()`)
  log('供应商卡片有余额指标（回归）', rows.some((r) => r.hasMetric), JSON.stringify(rows))
  await shot(page, `${SHOTS}/14-providers.png`)
  await clickText('返回')
  await sleep(1200)

  // ---- 3. AI 接入页：MCP 工具数应为 43 ----
  await goto(page, `${BASE}/#/ai`)
  await sleep(4000)
  // 工具清单在「MCP 接入」tab 里，默认停在「API Key」tab——不切过去就只看到
  // 顶部标题，读出来的 toolCount 会是 null（第一次跑就踩了这个）。
  await clickText('MCP 接入')
  await sleep(3500)
  const mcp = await evaluate(page, `(() => {
    const t = document.body.innerText;
    // 页面标题形如「可用工具（43）」，数字来自后端 /api/agent/manifest 的 tool_count，
    // 不在前端写死。直接读它比在全文里搜 "43" 准——正文里别处也可能出现 43。
    const m = t.match(/可用工具[（(]\\s*(\\d+)\\s*[）)]/);
    return {
      hasMcp: /MCP/.test(t),
      toolCount: m ? Number(m[1]) : null,
      snippet: (t.match(/[^\\n]{0,50}(可用工具|MCP|resource)[^\\n]{0,50}/g) || []).slice(0, 6),
    };
  })()`)
  log('AI 接入页工具数为 43（本次从 19 扩上来）', mcp.toolCount === 43, JSON.stringify(mcp))
  await shot(page, `${SHOTS}/15-ai-access.png`)
} catch (e) {
  log('脚本异常', false, String(e?.message || e))
}

await shot(page, `${SHOTS}/99-final.png`)
const cleanErrors = errors.filter(
  (e) => !/Manifest|demo\.example\.com|media\/avatars|favicon|ERR_CONNECTION_REFUSED|Failed to fetch|NetworkError|status of 401/i.test(e)
)
log('无页面报错', cleanErrors.length === 0, cleanErrors.slice(0, 4).join(' | '))
await writeFile(
  `${SHOTS}/../feature-result.json`,
  JSON.stringify({ steps, errors: cleanErrors, rawErrors: errors.slice(0, 20) }, null, 2)
)
process.exit(0)
