"""MCP OAuth 的授权同意页：一个**自带样式、不依赖前端产物**的独立页面。

为什么不用 SPA 页面
------------------
独立部署的实例（NAS 上那个专门给远程 Agent 用的 ``platform-api-mcp``）跑着
``PLATFORM_SERVE_FRONTEND=false``，根本没有前端产物。同意页若住在 SPA 里，
那个实例上点「同意」只会得到空白页——而它恰恰是最需要这个页面的部署。

为什么不用模板引擎
-----------------
整个仓库没有模板依赖（前端是 Vue SPA），为一张页面引入 Jinja2 是新的运行时依赖，
升级镜像时多一个可能装不上的东西。这里用 ``str`` 拼 HTML，转义集中在一个函数里。

样式取仓库已选定的设计方向「包豪斯纸品」的令牌值（暖米白底、硬边框、零圆角、
砖红强调、偏移阴影），与工作台视觉一致；同时跟随系统深浅色。**不 import 任何
CSS 文件**：独立实例上没有 ``/assets``。
"""

from __future__ import annotations

import html
import json

# scope → 给人看的一句话。措辞刻意写「能做什么」，不写抽象名词：管理员在这一页
# 上做的是一次**授权决定**，看不懂后果的授权等于没确认。
SCOPE_LABELS: dict[str, str] = {
    "read": "读取账号、素材、评论、数据看板等全部查询能力",
    "breakdown": "认领爆款拆解任务并回传报告（会写入素材的拆解结论）",
    "operate": "建采集任务、触发同步、扫码登录等写操作",
    "admin": "修改系统设置与接入配置",
}

_CSS = """
:root{
  --bg:oklch(0.955 0.012 88);--surface:oklch(0.985 0.008 90);--surface-2:oklch(0.935 0.016 88);
  --ink:oklch(0.20 0.010 60);--ink-2:oklch(0.34 0.012 60);--muted:oklch(0.52 0.014 62);
  --line:oklch(0.24 0.012 60);--line-soft:oklch(0.86 0.016 84);
  --accent:oklch(0.55 0.20 28);--accent-ink:oklch(0.99 0.006 90);--accent-soft:oklch(0.93 0.06 40);
  --ok:oklch(0.52 0.13 158);--danger:oklch(0.55 0.20 28);--danger-soft:oklch(0.93 0.06 30);
  --shadow:3px 3px 0 oklch(0.24 0.012 60);
  --font:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Hiragino Sans GB','Microsoft YaHei',system-ui,sans-serif;
  --mono:ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,monospace;
}
@media (prefers-color-scheme: dark){
  :root{
    --bg:oklch(0.19 0.010 60);--surface:oklch(0.235 0.012 62);--surface-2:oklch(0.28 0.014 62);
    --ink:oklch(0.95 0.008 88);--ink-2:oklch(0.80 0.010 80);--muted:oklch(0.63 0.012 70);
    --line:oklch(0.40 0.014 66);--line-soft:oklch(0.31 0.012 64);
    --accent:oklch(0.68 0.18 30);--accent-ink:oklch(0.16 0.02 60);--accent-soft:oklch(0.30 0.06 34);
    --ok:oklch(0.70 0.14 158);--danger:oklch(0.68 0.18 28);--danger-soft:oklch(0.30 0.06 30);
    --shadow:3px 3px 0 oklch(0.44 0.014 66);
  }
}
*{box-sizing:border-box}
html,body{height:100%}
body{
  margin:0;background:var(--bg);color:var(--ink);font-family:var(--font);
  font-size:14px;line-height:1.6;display:flex;align-items:center;justify-content:center;
  padding:32px 20px;
}
main{width:100%;max-width:600px}
.brand{display:flex;align-items:center;gap:10px;margin-bottom:22px}
.brand svg{flex:none}
.brand b{font-size:15px;letter-spacing:.02em}
.brand span{color:var(--muted);font-size:12px}
.panel{background:var(--surface);border:2px solid var(--line);box-shadow:var(--shadow)}
.panel > header{padding:22px 24px 18px;border-bottom:2px solid var(--line)}
h1{margin:0 0 6px;font-size:21px;line-height:1.3;letter-spacing:-.01em}
.sub{margin:0;color:var(--muted);font-size:13px}
.app{display:flex;align-items:center;gap:12px;margin-top:16px}
.app .avatar{
  width:40px;height:40px;flex:none;border:2px solid var(--line);background:var(--accent-soft);
  display:flex;align-items:center;justify-content:center;font-weight:700;font-size:16px;
  color:var(--ink);overflow:hidden;
}
.app .avatar img{width:100%;height:100%;object-fit:cover}
.app .who{min-width:0}
.app .who strong{display:block;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.app .who code{font-family:var(--mono);font-size:11px;color:var(--muted)}
.body{padding:22px 24px}
section + section{margin-top:22px}
h2{margin:0 0 10px;font-size:11px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted);font-weight:600}
ul.scopes{list-style:none;margin:0;padding:0;border:1px solid var(--line-soft)}
ul.scopes li{display:flex;gap:10px;padding:10px 12px;border-bottom:1px solid var(--line-soft)}
ul.scopes li:last-child{border-bottom:none}
ul.scopes code{font-family:var(--mono);font-size:11px;background:var(--surface-2);border:1px solid var(--line-soft);padding:1px 6px;align-self:flex-start;flex:none}
ul.scopes span{color:var(--ink-2);font-size:13px}
label.pick{display:block;font-size:12px;color:var(--muted);margin-bottom:6px}
select{
  width:100%;padding:10px 12px;font-family:var(--font);font-size:13px;color:var(--ink);
  background:var(--surface-2);border:2px solid var(--line);border-radius:0;appearance:none;
  background-image:linear-gradient(45deg,transparent 50%,var(--ink) 50%),linear-gradient(135deg,var(--ink) 50%,transparent 50%);
  background-position:calc(100% - 18px) 50%,calc(100% - 13px) 50%;
  background-size:5px 5px,5px 5px;background-repeat:no-repeat;padding-right:38px;
}
select:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.hint{margin:8px 0 0;font-size:12px;color:var(--muted)}
.keynote{margin:10px 0 0;padding:10px 12px;background:var(--surface-2);border:1px solid var(--line-soft);font-size:12px;color:var(--ink-2)}
.keynote b{color:var(--ink)}
footer{display:flex;gap:10px;padding:18px 24px;border-top:2px solid var(--line);flex-wrap:wrap}
button{
  font-family:var(--font);font-size:13px;font-weight:600;padding:10px 20px;border:2px solid var(--line);
  border-radius:0;cursor:pointer;transition:transform .12s cubic-bezier(.22,1,.36,1),box-shadow .12s cubic-bezier(.22,1,.36,1);
}
button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button:active{transform:translate(2px,2px);box-shadow:none!important}
button[disabled]{opacity:.45;cursor:not-allowed;transform:none!important}
.primary{background:var(--accent);color:var(--accent-ink);box-shadow:var(--shadow);flex:1;min-width:160px}
.primary:hover:not([disabled]){transform:translate(1px,1px);box-shadow:2px 2px 0 var(--line)}
.ghost{background:transparent;color:var(--ink-2)}
.ghost:hover{background:var(--surface-2);color:var(--ink)}
.err{margin:0 0 16px;padding:12px 14px;border:2px solid var(--danger);background:var(--danger-soft);color:var(--ink);font-size:13px}
.err b{display:block;margin-bottom:2px}
.warn{border-color:var(--accent);background:var(--accent-soft)}
.meta{margin-top:18px;font-size:11px;color:var(--muted);text-align:center}
.meta code{font-family:var(--mono)}
@media (max-width:520px){
  body{padding:0}
  main{max-width:none}
  .panel{border-left:none;border-right:none;box-shadow:none}
  .brand{padding:16px 18px 0}
  footer{flex-direction:column-reverse}
  .primary{width:100%}
}
"""

_LOGO = (
    '<svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true">'
    '<rect x="1" y="1" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2"/>'
    '<path d="M7 8l6 6-6 6M14 20h6" stroke="currentColor" stroke-width="2" fill="none"/>'
    "</svg>"
)


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _first_letter(name: str) -> str:
    for ch in (name or "").strip():
        if ch.isalnum():
            return ch.upper()
    return "A"


def render_error(title: str, detail: str, *, status: int = 400) -> tuple[int, str]:
    """错误页。用户看到这一页时的真实处境是「刚才那一步没成」，所以除了原因还要
    给一条明确的下一步动作，而不是只把错误码丢出来。"""
    body = f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)} · 星算工作台</title><style>{_CSS}</style></head>
<body><main>
  <div class="brand">{_LOGO}<div><b>星算工作台</b><br><span>MCP 授权</span></div></div>
  <div class="panel">
    <header><h1>{_esc(title)}</h1></header>
    <div class="body">
      <p class="err"><b>授权未能完成</b>{_esc(detail)}</p>
      <p class="hint">请回到发起接入的客户端重新连接一次，它会自动开一个新的授权请求。</p>
    </div>
  </div>
</main></body></html>"""
    return 400 if status is None else status, body


def render_consent(
    *,
    request: dict,
    keys: list[dict],
    scopes: list[str],
    action_url: str,
    logged_in: bool,
    login_url: str,
) -> str:
    """同意页主体。

    ``keys`` 为可选的 API Key 列表（只含 id/name/scopes/prefix，**绝不含明文**）。
    一把都没有时不给「同意」按钮：没有身份可授权，点下去只会得到一条服务端错误。
    """
    client_name = request.get("client_name") or request.get("client_id") or "未知应用"
    client_uri = request.get("client_uri") or ""
    logo = request.get("logo_uri") or ""

    avatar = (
        f'<img src="{_esc(logo)}" alt="">'
        if logo
        else _esc(_first_letter(client_name))
    )
    who_sub = (
        f'<code>{_esc(request.get("client_id", ""))}</code>'
        if not client_uri
        else f'<code>{_esc(client_uri)}</code>'
    )

    scope_items = "".join(
        f'<li><code>{_esc(s)}</code><span>{_esc(SCOPE_LABELS.get(s, s))}</span></li>' for s in scopes
    ) or '<li><span>无（仅能确认你的身份）</span></li>'

    if keys:
        options = "".join(
            f'<option value="{_esc(k["id"])}">{_esc(k["name"])}'
            f'（{_esc("、".join(k["scopes"]) or "无 scope")}）</option>'
            for k in keys
        )
        picker = f"""<section>
      <h2>用哪个身份执行</h2>
      <label class="pick" for="key">API Key</label>
      <select id="key" name="api_key_id" required>{options}</select>
      <p class="hint">授权后，这个应用能做的事就是这把 Key 能做的事，并受它的每分钟限流约束。</p>
      <p class="keynote">令牌只带走上面列出的权限。这把 Key 被禁用或删除时，令牌立即失效。</p>
    </section>"""
        buttons = f"""<button type="submit" class="primary" name="decision" value="approve">同意并授权</button>
      <button type="submit" class="ghost" name="decision" value="deny">拒绝</button>"""
        disabled = ""
    else:
        picker = """<section>
      <h2>用哪个身份执行</h2>
      <p class="err warn"><b>还没有可用的 API Key</b>先在「AI 接入」页创建一把 Key，再回来授权。</p>
    </section>"""
        buttons = '<button type="button" class="primary" disabled>没有可授权的身份</button>'
        disabled = " disabled"

    login_note = ""
    if not logged_in:
        # 管理员会话在这里是必须的：同意页是「人来拍板」的地方，不能匿名通过。
        login_note = (
            '<p class="err warn"><b>需要先登录工作台</b>'
            f'<a href="{_esc(login_url)}">去登录</a>，登录后刷新本页即可继续。</p>'
        )

    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>授权 {_esc(client_name)} · 星算工作台</title><style>{_CSS}</style></head>
<body><main>
  <div class="brand">{_LOGO}<div><b>星算工作台</b><br><span>MCP 授权</span></div></div>
  <div class="panel">
    <header>
      <h1>授权一个应用访问你的工作台</h1>
      <p class="sub">它会以你的名义调用平台的 MCP 工具。确认下面两件事再继续。</p>
      <div class="app">
        <div class="avatar">{avatar}</div>
        <div class="who"><strong>{_esc(client_name)}</strong>{who_sub}</div>
      </div>
    </header>
    <form method="post" action="{_esc(action_url)}">
      <div class="body">
        {login_note}
        <section>
          <h2>它能做什么</h2>
          <ul class="scopes">{scope_items}</ul>
        </section>
        {picker}
      </div>
      <footer>{buttons}</footer>
    </form>
  </div>
  <p class="meta">授权由你随时可撤销：在「AI 接入」页禁用对应 Key 即刻生效。</p>
</main></body></html>"""


def render_success(redirect_uri: str) -> str:
    """同意后的落地页。

    为什么不是直接 302：顶层导航到 302 会把浏览器带去客户端的回调地址，而某些
    客户端（沙箱 iframe、外部浏览器与桌面应用分离）根本收不到那次跳转。这里先
    渲染一页，由它去跳，同时留一个手动的「继续」链接作为兜底。
    """
    target = _esc(redirect_uri)
    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>授权完成 · 星算工作台</title><style>{_CSS}</style>
<script>location.replace({json.dumps(redirect_uri)});</script>
</head><body><main>
  <div class="brand">{_LOGO}<div><b>星算工作台</b><br><span>MCP 授权</span></div></div>
  <div class="panel">
    <header><h1>授权完成</h1><p class="sub">正在把结果交回客户端，请稍候。</p></header>
    <div class="body">
      <p class="hint">如果页面没有自动跳转，点下面的链接继续：
        <a href="{target}">回到应用</a></p>
    </div>
  </div>
</main></body></html>"""
