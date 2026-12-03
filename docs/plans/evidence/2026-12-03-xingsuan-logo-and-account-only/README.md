# 星算换成官方标志 + 星算只留账号登录一条路

- **改动 commit**：`e04c674`（main）
- **验收环境**：本地隔离实例 `127.0.0.1:9188`，空 sqlite 库，正式前端产物
  （`PLATFORM_SERVE_FRONTEND=true` + `npm run build:release`）
- **验收方式**：真实浏览器 + CDP `Input` 域真实鼠标/键盘事件，全程点用户会点的按钮
- **账号**：真实星算账号（凭据不落仓库/日志/截图）

## 改了什么

### 1. 官方标志替换旧的星形图标

用户给了两张星算官方标志：深蓝方底版和浅色。页面是米白纸面（`--bg: oklch(0.955 0.012 88)`），
所以用深底版；浅底版留在 `public/brand/xingsuan-logo-light.png` 给将来的深色主题。

| 位置 | 之前 | 现在 |
|---|---|---|
| 页顶 `.xs-connect` | Element `StarFilled` 图标套强调色方块 | 官方标志 40px，一条 `--ink` 硬边 |
| 供应商列表星算卡片 | 无标志，只能读文字 | 同名标志 28px，跟供应商名并排 |

商标自带深底，所以不再套外层色块——套上去会变成两层方框。

### 2. 星算不再要 API Key

用户的原话是「密钥不需要了，你不是登录账户了么，直接走账户不就行了」。删掉的是整条岔路，
不是只藏按钮：

| 删掉的 | 位置 |
|---|---|
| 「已有密钥？改用粘贴 API Key」按钮 | 页脚 + 接入弹窗里各一个 |
| 「还没有星算AI密钥？前往官网获取」链接 | 接入弹窗 |
| `xsManual` 状态机 / `openManualKeyEntry()` / `useManualEntry()` | 脚本 |
| `.xingsuan-link` 样式 | CSS |

星算预设现在只剩一段说明 + 一个「去上面用账号登录」按钮，弹窗底部也不再出「导入」
（那会把用户引到一条需要密钥的老路上去）。其他供应商的请求地址/API Key 流程原样保留。

### 3. 顺带修掉一个线上一直存在的静态托管缺陷

`app/main.py::_spa_fallback` 把路径参数写成了形参：

```python
def _spa_fallback(request: Request, full_path: str = ""):   # 恒为空串
```

Starlette 1.x 的 `request_response` 只把 `request` 传给 endpoint（见
`starlette/routing.py`），不会把路径参数当关键字实参展开。结果 `full_path` 永远是 `""`，
`candidate` 永远等于 static 根目录（不是文件），**`public/` 下的原样文件全部被回退成
`index.html`**：`/brand/*`、favicon、`site.webmanifest`。状态码仍是 200、页面也不报错，
只有 `content-type` 会露馅——所以肉眼和「无报错」断言都抓不到。

这不只是本地问题：v1.0.17 的 NAS 上 `/brand/login-illustration.png` 返回的就是
200 + `text/html` + 1231 字节。

改成从 `request.path_params` 取，并补了 `test_public_file_is_served_verbatim`
（先写失败用例、确认红，再改代码转绿）和 `test_unknown_path_still_falls_back_to_index`
（防止修完把 SPA 深链弄成 404）。

## 结论

| 项 | 结果 |
|---|---|
| 隔离实例 UI 验收 | **7/7 PASS**（`result.json`） |
| 后端全量测试 | **1526 passed, 2 skipped**（含新增 2 条静态托管回归） |
| 前端 `npm run check` | api 类型一致 + `tsc --noEmit` 通过 |
| 前端正式包构建 | `npm run build:release` ✓ built in 7.94s |
| 真实星算账号 | 余额 **¥6857.67**，导入 **44** 个模型 |

### 7 条断言的实测输出

```
PASS  页顶星算标志是真图片且已解码
      {"tag":"IMG","src":"/brand/xingsuan-logo-dark.png","nw":185,"nh":185,"w":42,"h":42,"complete":true}
PASS  页顶不再有「粘贴 API Key」回退入口            {"hasPasteEntry":false}
PASS  星算预设弹窗：只指回账号登录，无地址/密钥输入框
      {"hasRedirect":true,"fieldCount":0,"fields":[],"hasPasteButton":false,"buttons":["去上面用账号登录","关闭"]}
PASS  星算预设下没有「导入」按钮                     ["去上面用账号登录","关闭"]
PASS  真实账号登录后显示余额
      {"msg":"已接入 44 个模型，正在后台检测能力；检测通过的会自动分配","balance":"¥6857.67","modelCount":44}
PASS  供应商列表里星算卡片有官方标志
      [{"name":"星算AI · 自动分组（全部模型）（星聊）","logo":{"src":"/brand/xingsuan-logo-dark.png","nw":185,"complete":true}}]
PASS  无页面报错                                    （空）
```

`nw: 185` 是关键：只量 `getBoundingClientRect()` 拿到 42px 分不出「真图」和「裂图框」，
`naturalWidth > 0` + `complete` 才能证明字节真的解码了。

### 断言写错过一次，记下来

第一版把「弹窗里不许出现请求地址/密钥」写成搜 `请求地址` 这个词。它误报了：星算预设的说明句
本来就写着「不需要填**请求地址**和密钥」，否定句里含关键词。判据换成「真的输入控件数量
`fieldCount === 0`」，因为字段存在与否是可数的，文案里提到不可数。

同一次运行里还暴露了验收脚本自己的 bug：它把**星算账号密码**敲进了**工作台管理员登录框**，
于是卡在 `#/login`，后面全量成 `null`。修好后才是上面这份结果。

## 截图

| 文件 | 内容 |
|---|---|
| `shots/01-logo.png` | 页顶官方标志 + 账号登录卡片 |
| `shots/03-xingsuan-preset.png` | 星算预设弹窗只剩说明 + 指回账号登录 |
| `shots/04-after-login.png` | 真实账号登录后：余额 ¥6857.67、44 个模型 |
| `shots/05-provider-list-logo.png` | 供应商卡片带同一标志 |

## 没做的

- **没有发布新版本**。静态托管修复不在 v1.0.17 镜像里，NAS 上 `/brand/*` 现在仍是坏的，
  要发新版才能投递——按项目规则需要用户明确确认版本号后才能发。
- **NAS 上没跑真实星算账号登录**：账号密码是用户私有的，不写进仓库、日志或截图。
  真实账号的正例在本地隔离实例（本轮）。
- 浅色底版标志目前没有页面在用，只为将来的深色主题准备。
