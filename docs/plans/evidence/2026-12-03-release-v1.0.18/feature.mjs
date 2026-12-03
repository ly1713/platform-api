// v1.0.18 在 NAS 上的功能验收：标志替换 / 密钥入口收敛 / 静态文件真的回来了。
//
// 这一版的核心判据跟以往不同：以前 /brand/* 是「200 + index.html」，状态码永远好看，
// 所以「无报错」这类断言结构性地抓不到它。这里改成**量字节和 content-type**：
// 拿到的必须是 image/png 且长度等于仓库里那份文件的真实大小，否则就是又被 SPA 回退换了。
//
// 余额部分沿用 v1.0.17 的口径：真数字，或「未取到」+ 可追的上游报错，不许空白了事。
import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText, shot } from '../2026-12-02-release-v1.0.15/cdp.mjs'
import { writeFile } from 'node:fs/promises'
import { setTimeout as sleep } from 'node:timers/promises'

const BASE = process.env.NAS_BASE || 'http://192.168.2.4:9100'
const PASSWORD = process.env.NAS_PASSWORD
const SHOTS = process.env.SHOTS_DIR || '/tmp/nas18/shots'
const steps = []
const errors = []

// 仓库里那两张标志的真实字节数，用来证明 NAS 返回的是同一份文件而不是任意 200。
const LOGO_DARK_BYTES = 37449
const LOGO_LIGHT_BYTES = 34827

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
  // ---- 1. 静态文件：这一版真正要证明的东西 -------------------------------
  // 必须先落到真实页面再 fetch：在 about:blank 上相对 URL 解析不出来，
  // 会得到一个跟被测行为无关的 TypeError（第一版就这么误报了 6 条）。
  await goto(page, `${BASE}/#/login`)
  await sleep(1500)
  // 直接在浏览器里 fetch，不靠 img 标签——img 拿到 text/html 只会静默失败，
  // 连 console 都不出，所以必须自己看 content-type 和字节长度。
  const files = await evaluate(page, `(async () => {
    const out = {};
    for (const p of ['/brand/xingsuan-logo-dark.png', '/brand/xingsuan-logo-light.png',
                     '/favicon-32.png', '/site.webmanifest', '/brand/login-illustration.png']) {
      try {
        const r = await fetch(p, { cache: 'no-store' });
        const buf = await r.arrayBuffer();
        out[p] = { status: r.status, type: r.headers.get('content-type') || '',
                   bytes: buf.byteLength, cc: r.headers.get('cache-control') || '' };
      } catch (e) { out[p] = { error: String(e) }; }
    }
    return out;
  })()`)
  const dark = files['/brand/xingsuan-logo-dark.png'] || {}
  const light = files['/brand/xingsuan-logo-light.png'] || {}
  const favicon = files['/favicon-32.png'] || {}
  const manifest = files['/site.webmanifest'] || {}
  const illus = files['/brand/login-illustration.png'] || {}

  log('星算深色标志按 PNG 原样返回（不是被回退成 index.html）',
    dark.status === 200 && /image\/png/.test(dark.type || '') && dark.bytes === LOGO_DARK_BYTES,
    JSON.stringify(dark))
  log('星算浅色标志按 PNG 原样返回',
    light.status === 200 && /image\/png/.test(light.type || '') && light.bytes === LOGO_LIGHT_BYTES,
    JSON.stringify(light))
  log('favicon 是真图标（不是 HTML）',
    favicon.status === 200 && !/text\/html/.test(favicon.type || '') && favicon.bytes > 100,
    JSON.stringify(favicon))
  log('site.webmanifest 是真清单（不是 HTML）',
    manifest.status === 200 && !/text\/html/.test(manifest.type || '') && manifest.bytes > 50,
    JSON.stringify(manifest))
  log('历史品牌图 login-illustration 也恢复（v1.0.17 上这里是 200 + text/html + 1231 字节）',
    illus.status === 200 && /image\/png/.test(illus.type || '') && illus.bytes !== 1231 && illus.bytes > 10000,
    JSON.stringify(illus))
  log('原样文件带 no-cache（换标志后不会让用户看旧的）',
    /no-cache/.test(dark.cc || ''), JSON.stringify({ cc: dark.cc }))

  // 深链仍要回 index.html，不能因为修了静态文件把 SPA 路由弄死。
  const deep = await evaluate(page, `(async () => {
    const r = await fetch('/settings/deep/link', { cache: 'no-store' });
    const t = await r.text();
    return { status: r.status, type: r.headers.get('content-type') || '', isIndex: /<div id="app"/.test(t) };
  })()`)
  log('未知路径仍然回退 index.html（SPA 深链没被弄成 404）',
    deep.status === 200 && /text\/html/.test(deep.type || '') && deep.isIndex === true, JSON.stringify(deep))

  // ---- 2. 真登录 ---------------------------------------------------------
  await goto(page, `${BASE}/#/login`)
  await sleep(2000)
  await clickSelector(page, 'input[type=password]')
  await typeText(page, PASSWORD)
  await clickText('进入工作台')
  await sleep(3000)
  const loggedIn = !(await evaluate(page, `!!document.querySelector('input[type=password]')`))
  log('登录进入工作台', loggedIn, await evaluate(page, 'location.hash'))
  await shot(page, `${SHOTS}/01-login.png`)

  await goto(page, `${BASE}/#/models`)
  await sleep(3000)

  // ---- 3. 页顶标志是真的解码出来的图片 -----------------------------------
  const logo = await evaluate(page, `(async () => {
    const img = document.querySelector('.xs-connect .xs-mark');
    if (!img) return null;
    await img.decode().catch(() => {});
    const r = img.getBoundingClientRect();
    return { tag: img.tagName, src: img.getAttribute('src'), nw: img.naturalWidth, nh: img.naturalHeight,
             w: Math.round(r.width), h: Math.round(r.height), complete: img.complete };
  })()`)
  // naturalWidth>0 是关键：只量 boundingRect 拿到 42px 分不出真图和裂图框。
  log('页顶星算标志是真图片且已解码（不是裂图框）',
    !!logo && logo.tag === 'IMG' && logo.nw > 0 && logo.complete && (logo.src || '').includes('xingsuan-logo-dark'),
    JSON.stringify(logo))
  await shot(page, `${SHOTS}/02-page-logo.png`)

  // ---- 4. 「粘贴 API Key」整条回退路径必须消失 ---------------------------
  const manual = await evaluate(page, `(() => {
    const t = document.querySelector('.xs-connect')?.innerText || '';
    const btns = [...document.querySelectorAll('.xs-connect button, .xs-connect a')]
      .map(n => (n.textContent||'').trim());
    return {
      hasPasteEntry: /粘贴\\s*API\\s*Key/i.test(t),
      hasPasteButton: btns.some(b => /粘贴\\s*API\\s*Key/i.test(b)),
      buttons: btns,
    };
  })()`)
  log('页顶不再有「粘贴 API Key」入口',
    manual.hasPasteEntry === false && manual.hasPasteButton === false, JSON.stringify(manual))

  // ---- 5. 星算预设弹窗只指回账号登录，没有真输入控件 ---------------------
  await clickText('接入其他模型供应商')
  await sleep(1500)
  const dlg = await evaluate(page, `(() => {
    const d = document.querySelector('.el-dialog');
    if (!d) return null;
    const t = d.innerText || '';
    const btns = [...d.querySelectorAll('button')].map(b => (b.textContent||'').trim()).filter(Boolean);
    // 判据只看真输入控件：说明句里写着「不需要填请求地址和密钥」，按关键词匹配会误报。
    const fields = [...d.querySelectorAll('.el-input__inner, textarea')]
      .map(i => ({ type: i.type || i.tagName, placeholder: i.placeholder || '' }));
    return { hasRedirect: /去上面用账号登录/.test(t), fieldCount: fields.length, fields,
             buttons: btns, hasImport: btns.includes('导入') };
  })()`)
  log('星算预设弹窗：只指回账号登录，零个地址/密钥输入框',
    !!dlg && dlg.hasRedirect && dlg.fieldCount === 0, JSON.stringify(dlg))
  log('星算预设下没有「导入」按钮（不会误建一个要密钥的星算供应商）',
    !!dlg && dlg.hasImport === false, JSON.stringify(dlg?.buttons))
  await shot(page, `${SHOTS}/03-xingsuan-preset.png`)

  await page.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
  await sleep(800)

  // ---- 6. 余额指标（沿用 v1.0.17 口径）----------------------------------
  const bar = await evaluate(page, `(() => {
    const b = document.querySelector('.xs-account');
    const val = b?.querySelector('.xs-account-money .value');
    return b ? {
      balance: val?.textContent?.trim() || '',
      errorTitle: val?.getAttribute('title') || '',
      flag: b.querySelector('.metric-flag')?.textContent?.trim() || '',
      formOpen: !!document.querySelector('.xs-connect-form'),
    } : null;
  })()`)
  const realNumber = !!bar && /^¥\d+(\.\d+)?$/.test(bar.balance)
  const explainedMissing = !!bar && bar.balance === '—' && bar.flag === '未取到' && bar.errorTitle.length > 0
  log('余额指标给出明确结果（真数字，或「未取到」+ 可追的报错）', realNumber || explainedMissing,
    JSON.stringify({ balance: bar?.balance, flag: bar?.flag, errorTitle: (bar?.errorTitle || '').slice(0, 160) }))
  await shot(page, `${SHOTS}/04-balance.png`)

  // ---- 7. 供应商列表的星算卡片带同一标志 --------------------------------
  await clickText('供应商管理', { exact: true })
  await sleep(1500)
  const rows = await evaluate(page, `(() => {
    return [...document.querySelectorAll('.el-dialog .provider-row')].map(r => {
      const img = r.querySelector('.provider-logo');
      return {
        name: r.querySelector('b')?.textContent?.trim() || '',
        logo: img ? { src: img.getAttribute('src'), nw: img.naturalWidth, complete: img.complete } : null,
      };
    });
  })()`)
  const xs = rows.find((r) => r.name.includes('星算')) || null
  log('供应商列表里星算卡片有官方标志',
    !!xs && !!xs.logo && xs.logo.nw > 0 && (xs.logo.src || '').includes('xingsuan-logo-dark'),
    JSON.stringify(rows))
  await shot(page, `${SHOTS}/05-provider-list-logo.png`)

  // ---- 8. 窄屏不溢出 ----------------------------------------------------
  await page.send('Emulation.setDeviceMetricsOverride', { width: 420, height: 900, deviceScaleFactor: 1, mobile: false })
  await sleep(900)
  const narrow = await evaluate(page, `(() => {
    // 判据分两层，缺一层都会误判：
    // 1) **页面级**：文档本身不能宽过视口（scrollWidth <= innerWidth）。这层一旦坏，
    //    整页可以左右拖，是真 bug。
    // 2) **弹窗级**：弹窗宽度写死 720px（2026-10-12 起就这样，不是本轮引入），
    //    420px 下必然宽过视口。它没坏的条件是「容器自己可横向滚动」，而不是
    //    「子元素不超出视口」——后者永远不成立，按它判会把历史设计判成本轮回归。
    const dlg = document.querySelector('.el-dialog');
    const overlay = dlg?.closest('.el-overlay-dialog') || dlg?.parentElement;
    const ox = overlay ? getComputedStyle(overlay).overflowX : '';
    const reachable = ox === 'auto' || ox === 'scroll';
    // 关键按钮必须真的能滚到（不是被裁掉且滚不动）
    const del = [...document.querySelectorAll('.el-dialog button')].find(b => (b.textContent||'').trim() === '删除');
    if (del) del.scrollIntoView({ inline: 'nearest', block: 'nearest' });
    const delR = del?.getBoundingClientRect();
    return {
      docScrollW: document.documentElement.scrollWidth,
      vw: window.innerWidth,
      pageOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      overlayOverflowX: ox,
      dialogScrollable: reachable,
      deleteReachable: !!delR && delR.right <= window.innerWidth + 1 && delR.width > 0,
    };
  })()`)
  // 页面不溢出 + 弹窗可横向滚动 + 最右边的「删除」能滚进视口，三条都要成立。
  log('窄屏（420px）页面不横向溢出，弹窗可滚动且按钮可达',
    narrow.pageOverflow === false && narrow.dialogScrollable === true && narrow.deleteReachable === true,
    JSON.stringify(narrow))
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
