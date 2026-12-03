// 模型接入页：星算账号登录是否真的是一级入口。
// 全部用 CDP Input 域的真实鼠标/键盘事件，不调 el.click()、不改 README 里的说法。
// 用法：先起本地预览（前端 dist + 后端），再 `node ui-check.mjs`。
// 地址用 XSAI_UI_BASE 覆盖，默认 http://127.0.0.1:9188 。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from './cdp.mjs'
import { writeFile, mkdir } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = process.env.XSAI_UI_BASE || 'http://127.0.0.1:9188'
const HERE = new URL('.', import.meta.url).pathname
const SHOTS = `${HERE}shots`
await mkdir(SHOTS, { recursive: true })
const steps = []
const errors = []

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

async function clickText(text, { exact = false } = {}) {
  const box = await evaluate(page, `(() => {
    const t = ${JSON.stringify(text)};
    const nodes = [...document.querySelectorAll('button, a, .ui-btn, .ui-tab')];
    const el = nodes.find(n => {
      if (!n.offsetParent && getComputedStyle(n).position !== 'fixed') return false;
      if (n.disabled) return false;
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
  // 登录（拿 token 塞进 localStorage，等价于用户登录后进入工作台）
  await goto(page, `${BASE}/#/login`)
  const tok = await evaluate(page, `(async () => {
    // 空库要先 setup 设管理员密码，之后才是 login；已有密码的库 setup 会被拒，回落到 login。
    let d = {};
    try {
      const r = await fetch('/api/auth/setup', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ password: 'uitest123' }),
      });
      d = await r.json().catch(() => ({}));
    } catch {}
    if (!d.token) {
      const r = await fetch('/api/auth/login', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ password: 'uitest123' }),
      });
      d = await r.json().catch(() => ({}));
    }
    return d.token || '';
  })()`)
  await evaluate(page, `localStorage.setItem('token', ${JSON.stringify(tok)})`)
  await goto(page, `${BASE}/#/models`)
  await sleep(2500)
  await shot(page, `${SHOTS}/01-models-top.png`)

  const top = await evaluate(page, `(() => {
    const panel = document.querySelector('.xs-connect');
    const head = panel?.querySelector('.xs-connect-copy h2')?.textContent?.trim() || '';
    const inputs = [...(panel?.querySelectorAll('input') || [])].map(i => ({
      type: i.type, placeholder: i.placeholder, autocomplete: i.autocomplete,
    }));
    const btn = [...(panel?.querySelectorAll('button') || [])].map(b => (b.textContent||'').trim());
    const rect = panel?.getBoundingClientRect();
    const bodyText = document.body.innerText;
    return {
      hasPanel: !!panel,
      head,
      panelTop: rect ? Math.round(rect.top) : null,
      inputs,
      buttons: btn,
      // 面板的**表单区**里不能出现请求地址/密钥字段：只有邮箱、密码、一键启用。
      // 底部那行「已有密钥？改用粘贴 API Key」是回退入口，字面命中不算违规。
      formText: panel?.querySelector('.xs-connect-form')?.innerText || '',
      formHasBaseUrl: /请求地址|Base URL|API Key/.test(panel?.querySelector('.xs-connect-form')?.innerText || ''),
      pageHasRequestUrlField: /请求地址/.test(bodyText),
    };
  })()`)
  log('页顶就有星算账号登录面板', top.hasPanel && !!top.head, JSON.stringify({ head: top.head, panelTop: top.panelTop }))
  log(
    '表单区只有邮箱/密码（不需要请求地址或 API Key）',
    top.inputs.length >= 2 && !top.formHasBaseUrl,
    JSON.stringify({ inputs: top.inputs, formText: top.formText })
  )
  log('面板有一键启用按钮', top.buttons.some(b => b.includes('一键启用')), JSON.stringify(top.buttons))

  // 空着点「一键启用」：应给出「请填写邮箱和密码」，并把焦点送回邮箱框
  await clickText('一键启用', { exact: true })
  await sleep(900)
  const emptyAttempt = await evaluate(page, `(() => {
    const msg = document.querySelector('.xs-connect-msg')?.textContent?.trim() || '';
    const active = document.activeElement;
    return {
      msg,
      focusedPlaceholder: active?.getAttribute?.('placeholder') || '',
      activeTag: active?.tagName || '',
    };
  })()`)
  log(
    '空提交给出可读原因且焦点回到邮箱框',
    emptyAttempt.msg.includes('请填写') && emptyAttempt.focusedPlaceholder.includes('邮箱'),
    JSON.stringify(emptyAttempt)
  )
  await shot(page, `${SHOTS}/02-empty-submit.png`)

  // 真键盘输入：验证表单能把值收到（不是只渲染了控件）
  await clickSelector(page, '#xs-account-email input, input#xs-account-email, #xs-account-email')
  await typeText(page, 'nobody@example.com')
  const typed = await evaluate(page, `(() => {
    const el = document.querySelector('#xs-account-email');
    const input = el && el.tagName === 'INPUT' ? el : el?.querySelector('input');
    return input?.value || '';
  })()`)
  log('邮箱框能用真键盘输入收值', typed === 'nobody@example.com', JSON.stringify(typed))
  await clickSelector(page, '#xs-account-password input, input#xs-account-password, #xs-account-password')
  await typeText(page, 'wrong-password-for-ui-test')
  await shot(page, `${SHOTS}/03-filled.png`)

  // 用错误凭据真提交一次：验证请求确实打到 /api/model-access/xingsuan/login，
  // 且失败信息回到面板里（不是静默、也不是弹一个看不懂的框）。
  const callCaptured = new Promise((resolve) => {
    page.ws.on('message', (raw) => {
      const m = JSON.parse(raw.toString())
      if (m.method === 'Network.requestWillBeSent' && /xingsuan\/login/.test(m.params.request?.url || '')) {
        resolve({ url: m.params.request.url, method: m.params.request.method })
      }
    })
  })
  await clickText('一键启用', { exact: true })
  const call = await Promise.race([callCaptured, sleep(20000).then(() => null)])
  log('提交真的发到 /api/model-access/xingsuan/login', call?.method === 'POST', JSON.stringify(call))

  // 必须等「终态」再判：…登录中… 是进行中的中间文案，把它判成 PASS
  // 就等于「只要按钮点得动就算通过」，那不管后端返回什么都过。
  let result = null
  for (let i = 0; i < 40; i++) {
    await sleep(1000)
    result = await evaluate(page, `(() => {
      const msg = document.querySelector('.xs-connect-msg');
      return {
        text: msg?.textContent?.trim() || '',
        isErr: msg?.classList.contains('err') || false,
        busy: (document.querySelector('.xs-submit')?.textContent || '').includes('登录中'),
        stillOnPage: !!document.querySelector('.xs-connect'),
      };
    })()`)
    if (result.text && !result.busy) break
  }
  log(
    '登录失败时面板里给可读终态（不是进行中文案）',
    !!result?.text && !result.busy && result.isErr && !/正在/.test(result.text),
    JSON.stringify(result)
  )
  await shot(page, `${SHOTS}/04-login-result.png`)

  // 回退路径：已有密钥 → 打开粘贴密钥弹窗，字段齐全
  await clickText('已有密钥')
  await sleep(1200)
  const manual = await evaluate(page, `(() => {
    const d = [...document.querySelectorAll('.el-dialog')].filter(x => x.offsetParent).pop();
    const t = d?.innerText || '';
    const labels = [...(d?.querySelectorAll('label') || [])].map(l => l.textContent.trim());
    return { open: !!d, hasBaseUrl: /请求地址/.test(t), hasKey: /API Key/.test(t), labels: labels.slice(0, 8) };
  })()`)
  log('回退路径（粘贴 API Key）字段完整', manual.open && manual.hasBaseUrl && manual.hasKey, JSON.stringify(manual))
  await shot(page, `${SHOTS}/05-manual-fallback.png`)

  // 「接入其他模型供应商」弹窗默认停在该死的星算预设上：它不提供请求地址输入，
  // 而是把用户送回页顶的账号登录，并保留一条粘贴密钥的回退。
  await clickText('关闭', { exact: true })
  await sleep(1000)
  await clickText('接入其他模型供应商')
  await sleep(1400)
  const redirect = await evaluate(page, `(() => {
    const d = [...document.querySelectorAll('.el-dialog')].filter(x => x.offsetParent).pop();
    const t = d?.innerText || '';
    return {
      open: !!d,
      hasRedirect: /去上面用账号登录/.test(t),
      // 这个状态下不能出现请求地址输入框：星算走账号登录，不该让人手填地址
      hasBaseUrlField: [...(d?.querySelectorAll('label') || [])].some(l => l.textContent.includes('请求地址')),
      submitButtons: [...(d?.querySelectorAll('button') || [])].map(b => (b.textContent||'').trim()).filter(Boolean).slice(-4),
    };
  })()`)
  log(
    '「接入其他供应商」里星算预设不给填地址、只指回页顶登录',
    redirect.open && redirect.hasRedirect && !redirect.hasBaseUrlField && !redirect.submitButtons.includes('导入'),
    JSON.stringify(redirect)
  )
  await shot(page, `${SHOTS}/06-dialog-redirect.png`)

  // 点「去上面用账号登录」应关掉弹窗并把焦点送回页顶邮箱框
  const back = await clickText('去上面用账号登录')
  await sleep(1200)
  const afterBack = await evaluate(page, `(() => {
    const open = [...document.querySelectorAll('.el-dialog')].filter(x => x.offsetParent && x.getBoundingClientRect().height > 40);
    const panel = document.querySelector('.xs-connect');
    const r = panel?.getBoundingClientRect();
    return {
      dialogCount: open.length,
      panelInView: r ? r.top < window.innerHeight && r.bottom > 0 : false,
      focusedPlaceholder: document.activeElement?.getAttribute?.('placeholder') || '',
    };
  })()`)
  log(
    '弹窗的「去上面用账号登录」关窗并把焦点送回邮箱框',
    !!back && afterBack.dialogCount === 0 && afterBack.panelInView && afterBack.focusedPlaceholder.includes('邮箱'),
    JSON.stringify({ back, ...afterBack })
  )
  await shot(page, `${SHOTS}/06-back-to-top.png`)

  // 窄屏：面板不能溢出
  await page.send('Emulation.setDeviceMetricsOverride', { width: 420, height: 900, deviceScaleFactor: 1, mobile: false })
  await sleep(700)
  const narrow = await evaluate(page, `(() => {
    const p = document.querySelector('.xs-connect');
    const overflows = [...(p?.querySelectorAll('*') || [])].filter(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && (r.right > window.innerWidth + 1 || r.left < -1);
    }).length;
    return { overflows, scrollW: document.documentElement.scrollWidth, vw: window.innerWidth };
  })()`)
  log('窄屏（420px）不横向溢出', narrow.overflows === 0 && narrow.scrollW <= narrow.vw + 1, JSON.stringify(narrow))
  await shot(page, `${SHOTS}/07-narrow.png`)
} catch (e) {
  log('脚本异常', false, String(e?.message || e))
}

const cleanErrors = errors.filter((e) => !/favicon|Manifest|401|Failed to load resource/i.test(e))
log('无页面报错', cleanErrors.length === 0, cleanErrors.slice(0, 3).join(' | '))
await writeFile(`${HERE}ui-result.json`, JSON.stringify({ steps, errors: cleanErrors }, null, 2))
process.exit(0)
