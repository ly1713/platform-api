# 星算账号登录提到页顶：一键启用验收

- **背景**：用户反馈「星算的账号登录放在哪里了？我要的是登录完自动拿到模型，不用填请求地址和 API Key」。
- **结论**：后端本来就是一次请求完成全流程；问题在前端把入口藏在「添加模型」弹窗里。本次把账号登录提到页面一级入口，其它入口全部指回它。
- **验收方式**：两轮，都是真 Chromium。
  1. `ui-check.mjs` —— CDP `Input` 域真实鼠标/键盘事件，验**入口形态**（12/12），结果 `ui-result.json`，截图 `shots/`。
  2. `scripts/acceptance_xingsuan_login.py` —— Playwright，验**完整流程**（登录 → 验证码 → 导入 → 探测 → 自动分配 → 余额），
     星算站点用本地假站点顶替（真站点要账号密码，仓库里不该有），结果 `flow/result.json`、截图 `flow/`。

## NAS 上的事实（为什么用户会觉得入口不存在）

`fnos` 上 v1.0.15 的真实库：

```
ai_provider=2  ai_model=0  model_assignment=0  api_call_log=0
```

两个供应商都是 `credential_source='api_key'`（手工粘的密钥），模型表是空的——
说明**账号登录这条路在 NAS 上从来没被真正走过一次**，用户看到的就是「让你填地址和 Key」的那个状态。

## 后端本来就是「一键」

`POST /api/model-access/xingsuan/login` 一个请求里完成：

1. 账号密码登录 `https://xsai5.xyz`（需要时返回图形验证码）；
2. `list_group_models()` 拉取账号可用模型；
3. `provision_account()` 写供应商 + 加密密钥 + 模型清单，并给每个模型排一次能力探测；
4. worker 在探测通过后 `_assign_after_probe()` → `assign_after_probe()` 自动填空槽位
   （text_analysis / cover_classify / video_understanding）。

前端只在探测期间做轮询 + 重放 `POST /xingsuan/assign` 补齐；**关掉浏览器也不影响**。

## 前端改了什么

| 位置 | 之前 | 之后 |
|---|---|---|
| 页顶 | 星算官网营销条 | `.xs-connect` 面板：星算邮箱 + 密码 + 「一键启用」（验证码就地出现、失败原因就地显示） |
| 空状态 | 「添加模型」按钮 | 「用星算AI 账号一键启用」+「改用其他供应商」 |
| 供应商弹窗的星算预设 | 请求地址 + API Key 表单 | 无地址/无密钥字段，只有「去上面用账号登录」，关窗并把焦点送回邮箱框 |
| 工具栏 | 「添加模型」 | 「接入其他模型供应商」 |
| 装配清单动作 | `add_provider` / `import_models` | 都改成「去登录星算」并滚动聚焦页顶表单 |
| 页面右上 | 只一条「星算AI 官网」文字链 | 「立即注册」按钮（主按钮样式）+「星算AI 官网」 |
| 接入之后的页顶 | 还是那张空登录表单占着版面 | `.xs-account` 条：账号名 + 余额 + 「刷新余额」 + 「充值」；登录表单收起，可「换账号或重新登录」展开 |
| 供应商弹窗的星算卡片 | 只有余额/延迟指标 | 多一个「充值」按钮（别的供应商没有充值页，不给） |

**结果：从进入页面到模型自动接入，用户只需要打两次键盘（邮箱、密码）和一次点击，不需要知道中转地址是什么。**

「立即注册」是**必须**的：没有星算账号的人第一步不是登录。之前只有一条指向官网首页的文字链，
新用户得自己在官网里找注册入口。「立即注册」直接落到 `https://xsai5.xyz/register.html`。

## 入口形态验收（12/12 PASS，`ui-result.json`）

| 断言 | 实测 |
|---|---|
| 页顶就有账号登录面板 | `{"head":"用星算AI 账号登录，模型自动接进来","panelTop":163}` |
| 表单区只有邮箱/密码 | `formText="星算邮箱\n密码\n一键启用"`，无「请求地址 / API Key」 |
| 空提交给出可读原因且焦点回到邮箱 | `{"msg":"请填写星算邮箱和密码","focusedPlaceholder":"登录 xsai5.xyz 的邮箱"}` |
| 真键盘输入能收值 | `"nobody@example.com"` |
| 提交真的打到后端 | `POST /api/model-access/xingsuan/login` |
| 失败给可读终态（不是「正在…」） | `{"text":"邮箱或密码不正确（再错 1 次需要输入验证码）","isErr":true,"busy":false}` |
| 回退路径（粘贴 API Key）字段完整 | `请求地址 / 协议 / API Key / 检测开关` 齐全 |
| 星算预设不给填地址、只指回页顶 | `{"hasRedirect":true,"hasBaseUrlField":false,"submitButtons":["去上面用账号登录","已有密钥？改用粘贴 API Key","关闭"]}` |
| 点「去上面用账号登录」关窗并聚焦邮箱框 | `{"dialogCount":0,"panelInView":true,"focusedPlaceholder":"登录 xsai5.xyz 的邮箱"}` |
| 窄屏 420px 不横向溢出 | `{"overflows":0,"scrollW":420,"vw":420}` |
| 无页面报错 | 空 |

> 这条断言之前踩过坑：最初用「面板里出现文案就算通过」，结果 `正在登录星算…`（进行中）也能 PASS。
> 现在必须先拿到**终态**（非忙碌 + 带 `err` 样式 + 不含「正在」），上面那条 `isErr:true` 就是真终态。

## 完整流程验收（15/15 PASS，`flow/result.json`）

| 断言 | 实测 |
|---|---|
| 进页面就有账号登录，不用点按钮 | `.xs-connect` 直接可见 |
| 表单里没有请求地址 / API Key | 通过 |
| 密码错就地回显 | `邮箱或密码不正确（再错 2 次需要输入验证码）` |
| 验证码就地出现并可补输 | 通过 |
| 登录成功 | `已接入 3 个模型，正在后台检测能力；检测通过的会自动分配` |
| 成功之后没有遮罩残留 | 可见遮罩 0 个 |
| 面板上有「立即注册」并指向注册页 | 通过 |
| 登录后出现余额/充值条 | `余额 ¥1234.56 … 刷新余额 充值` |
| 「充值」指向星算钱包页 | `https://xsai5.xyz/wallet.html` |
| 登录后登录表单收起 | 通过 |
| 模型自动导入 | 3 行 |
| 三个槽位自动填好 | `text_analysis=2 / cover_classify=2 / video_understanding=1`，`prefilter` 仍为空（按要求不自动选） |
| 余额显示 | `余额 ¥1234.56` |
| 刷新失败保留旧值并标注 | `余额 ¥1234.56 上次` |
| 探测真的打了中转站 | 3 次（2 图 1 视频） |
| 密码没出现在别的请求、无 5xx、无控制台/页面报错 | 全空 |

### 顺手修掉的一个假阳性（脚本缺陷）

`no_overlay_after_success` 上一轮是 **FAIL**，报「登录成功后仍有遮罩 2 个」。查下来
Element Plus 关闭弹窗后会把 `.el-overlay` 留在 DOM 里（`display:none`），按数量数就把
**已经关掉的弹窗**当成了挡路的弹窗。断言已改成只数 `getBoundingClientRect()` 非零且
`display !== 'none'` 的遮罩，重跑后是 0 个。断言方向是对的（不该有东西挡着），只是判据写错了。

## 真实星算账号验收（12/12 PASS，`real-account/result.json`）

用户在 2026-12-02 提供了一次真实星算账号，本轮把成功分支真的跑了一遍。
隔离 sqlite 库 + 独立数据目录 + 已构建前端，跑在 `127.0.0.1:9188`；浏览器是
真 Chromium，登录走 CDP `Input` 域真实键盘事件（不是 `el.click()`）。
脚本 `real-account/check.mjs`，账号密码只从环境变量读，不进仓库。

| 断言 | 实测 |
|---|---|
| 面板上有「立即注册」并指向星算注册页 | `{"href":"https://xsai5.xyz/register.html","target":"_blank"}` |
| 未接入时不显示余额/充值块，登录表单直接展开 | `{"hasAccountBar":false,"formOpen":true}` |
| 提交真的发到 `/api/model-access/xingsuan/login` | `POST` |
| 真实账号登录成功 | `已接入 44 个模型，正在后台检测能力；检测通过的会自动分配` |
| 余额是真实数字 | `¥6857.74`（`/me` 的 `balance_cents`，不是占位符、无「未取到」旗标） |
| 「充值」直达星算钱包页 | `{"href":"https://xsai5.xyz/wallet.html","target":"_blank"}` |
| 接入后登录表单收起 | `{"formOpen":false}` |
| 「换账号或重新登录」能展开并聚焦邮箱框 | `focused="登录 xsai5.xyz 的邮箱"` |
| 账号下的模型真的导入了 | 44 行，`共 44 个模型 已启用 44` |
| 供应商弹窗里星算卡片也有「充值」 | `{"href":"https://xsai5.xyz/wallet.html","target":"_blank"}` |
| 窄屏 420px 不横向溢出 | `{"overflows":0,"scrollW":420,"vw":420}` |
| 无页面报错 | 空 |

截图 `real-account/shots/`（`02-filled.png` 里的真实邮箱与密码已涂掉）。

### 顺带观察到的真实探测结果（不改代码，只记录）

同一个隔离库里让真 worker 把 44 个模型全探一遍，终态是
`passed=5 / partial=3 / failed=36`，自动填好的槽位是 `text_analysis`、`cover_classify`
（都指向 `claude-opus-5`），`video_understanding` 没填上。两类原因都在上游，不在平台：

- **`failed` 里绝大多数是 `/v1/chat/completions` 返 `400`**，其中 `claude-haiku-5-5`、
  `claude-fable-5-2` 这类模型星算只接受 `/v1/messages`（探针的协议自动判定已经在别的
  claude 模型上正确切到 `anthropic`；这两个在判定失败前的候选顺序里先撞满了 chat 端点）。
  `qwen3-reranker-8b`、`qwen3-embedding-8b` 是重排/向量模型，本来就不吃 chat 请求。
- **`partial` 的三个 gemini 都是 `video=false`**，探测理由写得很直白：
  `模型未按时序读到画面：期望 red/blue/green，实际 ['', '', '']`——它们自称能吃视频，
  实际读不出画面。所以「视频理解」槽位留空是**正确结果**，不是漏填。

## 没验到的（如实说明）

- **NAS 上还没有跑过这一版**：本次的新 UI（页顶余额/充值条、立即注册按钮、供应商弹窗充值）
  只在本地隔离实例 + 真实星算账号上验过，还没有在 `fnos` 上验收，也还没发布新版本。
- **充值不能深链到弹窗**：星算的「充值」是 `wallet.html` 里动态 `import` 的页内弹窗
  （`openRechargeModal()`），没有 URL 参数或 hash 入口；`recharge.html` / `topup.html` /
  `billing.html` 都是 404。所以按钮最深只能落到 `/wallet.html`——那一页本身就是
  「我的余额」页，充值按钮就在余额旁边。另外平台**有意不保存**星算的登录态，所以点过去
  可能要在那边再登录一次，这一点 UI 上已经写成提示文案，没有假装能一步到位。

## 复现方式

```bash
source ~/.venvs/platform-api/bin/activate

# 1) 入口形态（CDP 真键鼠）
cd platform-api/web && npm run build:release          # 产物进 app/static/
cd .. && PLATFORM_SERVE_FRONTEND=true uvicorn app.main:app --port 9188 &
node docs/plans/evidence/2026-12-02-xingsuan-one-click-login/ui-check.mjs

# 2) 完整流程（Playwright + 本地假星算站点，自带隔离库和端口）
cd platform-api
ACCEPTANCE_CHROME=<chromium 可执行文件> \
ACCEPTANCE_EVIDENCE_DIR=$PWD/docs/plans/evidence/2026-12-02-xingsuan-one-click-login/flow \
python3 scripts/acceptance_xingsuan_login.py
```
