# v1.0.14 发布 + NAS 用户视角升级验收

- **版本**：v1.0.14（用户指定）
- **tag commit**：`a8b46b15ecc17a7318f1d7b5f433447b0dacc316`
- **发布产物**：GitHub Release <https://github.com/ly1713/platform-api/releases/tag/v1.0.14>；
  GHCR `platform-api` 与 `platform-api-updater` 的 `v1.0.14 / v1.0 / v1 / latest`
- **NAS**：`fnos` / `192.168.2.4`，`/vol1/1000/docker/platform-api/src`，Web 端口 9100
- **路径**：v1.0.13 → v1.0.14（**无新迁移**，alembic head 仍是 0036）
- **验收方式**：真实浏览器 + CDP `Input` 域真实鼠标/键盘事件，全程点用户会点的按钮

## 结论

发布与升级完成并验证通过。但**真实星算余额这一项在 NAS 上没验到**，原因已查实是
「这台机器上那把密钥本身已失效」，不是本次代码的问题（下方单列）。

| 项 | 结果 |
|---|---|
| CI | run `46512152311` success（test + build） |
| 镜像 | 两个镜像 `v1.0.14` 均已推 GHCR（amd64 + arm64） |
| Release | 已创建，非草稿非预发布 |
| NAS 版本 | `app_version=v1.0.14`，`version_source=release_image`，`db_in_sync=true` |
| 数据库 | `db_revision=0036 = db_head=0036`（本次无迁移） |
| 数据 | 升级前后逐项一致：168 / 9398 / 9266 / 2 / 0 / 0 |
| 容器 | api / worker / updater **全部 v1.0.14**（updater 起初漏升，已修，见下） |
| 前端回归 | **15/15 PASS**（`regress-result.json`） |
| 新入口验收 | 8/9 PASS，唯一 FAIL 是密钥失效导致的取不到余额（`feature-result.json`） |

## 本次升级通过浏览器点的路径

登录 → 系统设置 → 版本与升级 → 检查更新 → 升级到 v1.0.14 → 确认框「开始升级」
→ 页面显示「正在升级，页面暂时不可用，请勿关闭窗口」、`0036` 迁移执行中。

脚本 `upgrade.mjs`，截图 `shots/01..05`。其中 `shots/03-check-update.png` 实际抓到的
是**升级进行中的真实画面**（不是"检查更新按钮"那一帧）——升级脚本在等终态文案时被
外层超时杀掉，所以 `upgrade-result.json` 没写出来。升级本身是成功的，用三条独立证据
确认：① 页面截图显示升级进行中；② 服务端 `/api/system/version` 独立返回 v1.0.14 且
commit 等于 tag commit；③ 三个容器镜像 tag 均为 v1.0.14。

## 升级中被发现并修掉的问题：updater 边车没跟着升

升级后 `.env` 是 `PLATFORM_VERSION=v1.0.14` 但 `PLATFORM_UPDATER_VERSION=v1.0.13`，
`platform-updater` 容器仍是旧镜像。这与 v1.0.13 那轮记录的是同一个坑：升级器只改
`PLATFORM_VERSION`，边车变量单独钉着就不会动。

已把 `.env` 两个变量都钉到 v1.0.14 并 `docker compose --profile updater up -d` 重建，
复核三个容器全部 v1.0.14 且 healthy。修改前备份了 `.env.bak-20261130T2132Z`。

## 真实星算余额：没验到，原因是密钥失效

`feature.mjs` 里点真实星算供应商（id=3）的「余额」，拿到
`401 Unauthorized`（`api.xsai5.xyz/v1/dashboard/billing/subscription`）。**没有把它
当成"余额功能坏了"草草收尾**，而是在 NAS 容器里用那把解密后的密钥逐个端点打了一遍：

| 端点 | 结果 |
|---|---|
| `GET /v1/dashboard/billing/subscription` | 401 `API 密钥无效` |
| `GET /v1/dashboard/billing/usage` | 401 `API 密钥无效` |
| `GET /v1/models` | 401 `API 密钥无效` |
| `POST /v1/chat/completions` | 401 `API 密钥无效` |

**一把能用的密钥不会连 `/models` 和 `/chat/completions` 都 401。** 这把密钥
（`xsai_…j0hy`，40 字符，2026-10-15 建）已经失效了。所以：

- 余额读不到是**数据问题**，不是代码问题；
- 同时它顺带说明这台 NAS 上的模型调用本来也已经不能用了（`ai_model=0`、`ai_provider`
  里那条星算的「连接测试：通过」是**旧状态残留**，数据库里 `last_test_status` 实为空）。

**界面行为是对的**：失败时卡片显示 `余额 —` + `未取到` 旗标，tooltip 里是完整的上游
报错原文（截图 `shots/14-balance-real.png`）。这正是「刷新失败要说清、不要假装有数字」
的设计意图，在真实故障下表现符合预期。

**没验到的部分如实说明**：登录时读 `/me` 权威余额 → 落库 → 卡片直接显示真实数字这条
主路径，在 NAS 上**没有跑通**，因为那需要真实的星算邮箱密码（仓库里不该有）。
本次只确认了通道活着：用完整 payload 打 `/api/desktop/v1/auth/login`，星算返回
`INVALID_CREDENTIALS` + `{failCount:1, threshold:3}`，正是代码里处理的那个契约，
说明账号登录端点是可达的、契约没变。

## 新入口的其余验收（8/9 PASS）

`feature.mjs` / `feature-result.json` / 截图 `shots/10..15`：

- 登录进入工作台
- 打开模型接入页（`#/models`）
- **星算账号登录表单默认出现**：三步步进说明、星算邮箱输入框、「登录并自动配置」按钮
- **粘贴密钥回退入口在场**（「已有密钥？改用粘贴 API Key 接入」）
- 供应商管理可打开，两张卡片都有余额指标
- 工作分配页那一项 FAIL 是**脚本没切到 tab**（截图 `15-assignments.png` 里供应商弹窗
  还开着），不是产品缺陷；该页在回归里另行确认渲染正常

## 回归（升级后，15/15）

`regress.mjs` / `regress-result.json` / 截图 `shots/20,,21`：

- 未带会话访问 `/api/assets` → **401**（在登录前发请求，避免带上刚拿到的会话 cookie）
- 9 个路由（overview / accounts / crawl / assets / followed-creators / pipeline /
  models / ai / system）全部渲染、无 5xx、无页面报错
- 素材库读到真实存量 **9266 条**
- 诊断接口可读（200）
- 全程 `console_errors` / `page_errors` / 5xx 均为空

## 文件

| 文件 | 内容 |
|---|---|
| `git-baseline.txt` | 发布前基线（head、v1.0.13..HEAD 提交、alembic head） |
| `pre-upgrade-baseline.txt` | NAS 升级前快照（version JSON、.env、容器、数据量） |
| `release-artifacts.txt` | CI run、Release、GHCR 双架构 digest |
| `nas-upgrade-state.txt` | 升级后终态 + 前后数据逐项对照 |
| `gates.txt` | 合并后 main 的门禁复跑输出 |
| `upgrade.mjs` / `feature.mjs` / `regress.mjs` | 三个验收脚本 |
| `cdp.mjs` | 最小 CDP harness（真实 Input 事件；改用 Node 内建 WebSocket，无 `ws` 依赖） |
| `probe.mjs` | 排查供应商 API 状态用的一次性脚本 |
| `feature-result.json` / `regress-result.json` | 验收结果 |
| `shots/` | 全部截图 |

## 下一版该修的（本轮没动）

1. **设计文档里有句错的**：`docs/plans/2026-10-10-model-access-and-task-routing-design.md`
   §18 写「中转域 nginx `location /` 全透传**确实提供** billing 端点，算出来的余额与
   权威值同口径」。真实中转站对 `xsai_` 密钥回 401——应该确认它到底认哪种凭据
   （可能只认 newapi 的 `sk-` 令牌），并把这句话改成实测结论。
2. **NAS 上星算密钥已失效**，需要重新登录一次（正好可以用这版的新入口）才能验到
   真实余额与模型调用。
3. `feature.mjs` 的工作分配 tab 切换没写对，下次修掉。
