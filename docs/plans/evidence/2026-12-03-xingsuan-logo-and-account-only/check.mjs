// 真实星算账号 + 真实浏览器：验证 logo 替换与「不再出现 API Key 入口」。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from '/www/wwwroot/xsai-workbench/platform-api/docs/plans/evidence/2026-12-02-release-v1.0.15/cdp.mjs'
import { mkdir, writeFile } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = process.env.XS_BASE || 'http://127.0.0.1:9188'
const SHOTS = process.env.XS_SHOTS || '/tmp/xslogo/shots'
const EMAIL = process.env.XS_EMAIL || ''
const PASSWORD = process.env.XS_PASSWORD || ''
// 工作台管理员密码（隔离实例自己的），跟星算账号密码是两回事——
// 之前这里错用了 PASSWORD，结果卡在 #/login 上，后面全量成 null。
const ADMIN_PASSWORD = process.env.XS_ADMIN_PASSWORD || 'uitest123'
const steps = []
const errors = []
await mkdir(SHOTS, { recursive: true })

function log(name, ok, detail) {
  steps.push({ step: name, ok, detail: detail ?? '' })
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  ' + detail : ''}`)
}

if (!EMAIL || !PASSWORD) { console.error('缺少 XS_EMAIL / XS_PASSWORD'); process.exit(2) }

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
    return { x: r.x + r.width/2, y: r.y + r.height/2 };
  })()`)
  if (!box) return null
  await clickAt(page, box.x, box.y)
  return box
}

try {
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  await clickSelector(page, 'input[type=password]')
  await typeText(page, ADMIN_PASSWORD)
  await clickText('进入工作台')
  await sleep(3000)

  await goto(page, `${BASE}/#/models`)
  await sleep(3000)

  // 1. logo 真的加载出来了（naturalWidth>0 才算，否则就是个裂图框）
  const logo = await evaluate(page, `(async () => {
    const img = document.querySelector('.xs-connect .xs-mark');
    if (!img) return null;
    await img.decode().catch(() => {});
    const r = img.getBoundingClientRect();
    return { tag: img.tagName, src: img.getAttribute('src'), nw: img.naturalWidth, nh: img.naturalHeight,
             w: Math.round(r.width), h: Math.round(r.height), complete: img.complete };
  })()`)
  log('页顶星算标志是真图片且已解码',
    !!logo && logo.tag === 'IMG' && logo.nw > 0 && logo.complete && logo.src.includes('xingsuan-logo-dark'),
    JSON.stringify(logo))
  await shot(page, `${SHOTS}/01-logo.png`)

  // 2. 页面上不该再有「粘贴 API Key」这条回退入口
  const manual = await evaluate(page, `(() => {
    const t = document.querySelector('.xs-connect')?.innerText || '';
    return { hasPasteEntry: /粘贴\\s*API\\s*Key/i.test(t), text: t.slice(0, 300) };
  })()`)
  log('页顶不再有「粘贴 API Key」回退入口', !manual.hasPasteEntry, JSON.stringify(manual))
  await shot(page, `${SHOTS}/02-no-manual-entry.png`)

  // 3. 打开「接入模型供应商」弹窗：星算预设只指回账号登录，不给地址/密钥字段，也不给「导入」
  await clickText('接入其他模型供应商')
  await sleep(1500)
  const dlg = await evaluate(page, `(() => {
    const d = document.querySelector('.el-dialog');
    if (!d) return null;
    const t = d.innerText || '';
    const btns = [...d.querySelectorAll('button')].map(b => (b.textContent||'').trim()).filter(Boolean);
    const fields = [...d.querySelectorAll('.el-input__inner, textarea')].map(i => ({
      type: i.type || i.tagName, placeholder: i.placeholder || '', value: i.value || '',
    }));
    return {
      hasRedirect: /去上面用账号登录/.test(t),
      // 判据只能看「有没有真的输入控件」，不能搜文字：说明句里本来就写着
      // 「不需要填请求地址和密钥」，按词匹配会把这个否定句当成字段存在。
      fieldCount: fields.length,
      fields,
      hasPasteButton: btns.some(b => /粘贴/.test(b)),
      buttons: btns,
    };
  })()`)
  log('星算预设弹窗：只指回账号登录，无地址/密钥输入框',
    !!dlg && dlg.hasRedirect && dlg.fieldCount === 0 && !dlg.hasPasteButton,
    JSON.stringify(dlg))
  log('星算预设下没有「导入」按钮（不会误建一个要密钥的星算供应商）',
    !!dlg && !dlg.buttons.includes('导入'), JSON.stringify(dlg?.buttons))
  await shot(page, `${SHOTS}/03-xingsuan-preset.png`)

  // 4. 关掉弹窗，回到页顶走主路径：登录之后再看供应商列表里的卡片标志。
  await page.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await sleep(800)

  // 5. 真登录：把这个空库接上真实账号，确认新 UI 下主路径仍然通
  const emailBox = await evaluate(page, `(() => {
    const i = document.querySelector('#xs-account-email');
    if (!i) return null;
    i.scrollIntoView({block:'center'});
    const r = i.getBoundingClientRect();
    return { x: r.x + r.width/2, y: r.y + r.height/2 };
  })()`)
  if (emailBox) {
    await clickAt(page, emailBox.x, emailBox.y)
    await typeText(page, EMAIL)
    await clickSelector(page, '#xs-account-password')
    await typeText(page, PASSWORD)
    await clickText('一键启用', { exact: true })
    await sleep(9000)
  }
  const after = await evaluate(page, `(() => {
    const b = document.querySelector('.xs-account');
    const val = b?.querySelector('.xs-account-money .value');
    return {
      msg: document.querySelector('.xs-connect-msg')?.textContent?.trim() || '',
      balance: val?.textContent?.trim() || '',
      modelCount: document.querySelectorAll('.ui-panel .ui-table tbody tr').length,
      flag: b?.querySelector('.metric-flag')?.textContent?.trim() || '',
    };
  })()`)
  log('真实账号登录后显示余额', /^¥\d/.test(after.balance), JSON.stringify(after))
  await shot(page, `${SHOTS}/04-after-login.png`)

  // 6. 登录后供应商列表里星算卡片带 logo
  await clickText('供应商管理', { exact: true })
  await sleep(1800)
  const row = await evaluate(page, `(() => {
    const rows = [...document.querySelectorAll('.el-dialog .provider-row')];
    return rows.map(r => {
      const img = r.querySelector('.provider-logo');
      return {
        name: r.querySelector('b')?.textContent?.trim() || '',
        logo: img ? { src: img.getAttribute('src'), nw: img.naturalWidth, complete: img.complete } : null,
      };
    });
  })()`)
  const xs = row.find((r) => r.name.includes('星算')) || null
  log('供应商列表里星算卡片有官方标志',
    !!xs && !!xs.logo && xs.logo.nw > 0 && xs.logo.src.includes('xingsuan-logo-dark'),
    JSON.stringify(row))
  await shot(page, `${SHOTS}/05-provider-list-logo.png`)
} catch (e) {
  log('脚本异常', false, String(e?.message || e))
}

await shot(page, `${SHOTS}/99-final.png`)
const clean = errors.filter((e) => !/Manifest|demo\.example\.com|media\/avatars|favicon|ERR_CONNECTION|Failed to fetch|NetworkError|401|Failed to load resource/i.test(e))
log('无页面报错', clean.length === 0, clean.slice(0, 4).join(' | '))
await writeFile((process.env.XS_RESULT || '/tmp/xslogo/result.json'), JSON.stringify({ steps, errors: clean, rawErrors: errors.slice(0, 20) }, null, 2))
process.exit(0)
