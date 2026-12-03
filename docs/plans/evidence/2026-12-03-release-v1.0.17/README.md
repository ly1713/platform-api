# v1.0.17 发布 + NAS 用户视角升级验收

- **版本**：v1.0.17（用户指定）
- **tag commit**：`71cd406d8745739c15939853b6f445abb4b09f73`
- **发布产物**：GitHub Release <https://github.com/ly1713/platform-api/releases/tag/v1.0.17>；
  GHCR `platform-api` 与 `platform-api-updater` 的 `v1.0.17 / v1.0 / v1 / latest`
- **NAS**：`fnos` / `192.168.2.4`，`/vol1/1000/docker/platform-api/src`，Web 端口 9100
- **路径**：v1.0.16 → v1.0.17（**无新迁移**，alembic head 仍是 0036）
- **验收方式**：真实浏览器 + CDP `Input` 域真实鼠标/键盘事件，全程点用户会点的按钮

## 为什么又发了一版

v1.0.16 发布后，NAS 截图 `2026-12-03-release-v1.0.16/shots/04-provider-dialog.png`
暴露了一个排版缺陷：星算卡片右下操作区挤了 6 个按钮（充值/测试连接/读取模型/编辑/停用/删除），
720px 宽放不下，「充值」被挤到单独一行，看起来像没对齐的意外。

修复提交是 `71cd406`（把「充值」从操作区挪到余额/延迟那一排）。但**升级器比较的是版本字符串、
不是 commit**——把 v1.0.16 这个 tag 重打到新 commit 上，已经部署的 NAS 只会回一句
「当前已是最新，无需升级」，代码根本不会换。所以必须切一个新版本号 v1.0.17。

`v1.0.16` 的 tag 已被指回 `2d937ea`（NAS 实际跑过的那个 commit），让发布史与事实一致。

## 本次发布的内容

只有一处生产代码改动：`web/src/pages/ModelAccess.vue` 里把「充值」从 `.provider-actions`
移到 `.provider-metrics`。

| | v1.0.16 | v1.0.17 |
|---|---|---|
| 星算卡片「充值」位置 | 右下操作区第 6 个按钮 → 换行 | 余额/延迟右侧同一排第 3 格 |
| 右侧操作区 | 2 行（5 + 1） | 1 行（5 个） |

选它挪进指标行而不是把弹窗加宽，理由有两条：语义上充值本来就属于「钱」那块；指标行只有
余额和延迟两个，不缺横向空间。

## 结论

发布、升级、回归三项全部完成并验证通过。

| 项 | 结果 |
|---|---|
| CI | run `47019996464` success（test 4m10s + build） |
| 镜像 | 两个镜像 `v1.0.17` 均已推 GHCR（amd64 + arm64） |
| Release | 已创建（`2026-12-03T02:41:15Z`），非草稿非预发布 |
| NAS 版本 | `app_version=v1.0.17`，`commit=71cd406d…`（= tag commit），`db_in_sync=true` |
| 数据库 | `db_revision=0036 = db_head=0036`（本次无迁移） |
| 数据 | 升级后逐项一致：platform_account 2 / content_item 9399 / media_asset 9266 / creator_profile 749 / pipeline_run 368 / job_queue 1231 / ai_provider 2 / crawl_task 0 |
| 容器 | api / worker / **updater** 全部 v1.0.17（updater 又是漏升后手工修，见下） |
| 新 UI 验收 | **12/12 PASS**（`feature-result.json`） |
| 前端回归 | **16/16 PASS**（`regress-result.json`） |

## 升级走的真实路径

登录 → 系统设置 → 版本与升级（读到 `v1.0.16 / 2d937ea`）→ 检查更新（发现 v1.0.17）
→ 升级到 v1.0.17 → 确认框「开始升级」→ 页面报「升级成功」→ 终态
`v1.0.17 / 71cd406d8745739c15939853b6f445abb4b09f73`。

截图：`shots/02-version-before.png`、`03-check-update.png`、`04-upgrade-confirm.png`、
`05-upgrade-progress.png`、`06-upgrade-done.png`、`07-version-after.png`。

## 排版修复的验收判据（不靠肉眼看截图，直接量坐标）

`feature.mjs` 第 7 段量的是真实 DOM 几何：

```
PASS  「充值」与余额/延迟在同一排   {"metrics":[{"label":"余额","top":463},{"label":"延迟","top":463},{"label":"充值","top":463}],"metricTops":[463]}
PASS  右侧操作区回到单行           {"actionRows":1,"rechargeInActions":false}
```

三块指标 `top` 全等 → 同一基线；`actionRows=1` → 右侧没有溢出换行；`rechargeInActions=false`
→ 确认充值确实**不在**操作区了（防止只加了个副本、旧按钮还留着）。

截图 `shots/04-provider-dialog.png` 与此一致。

## 其余 UI 断言（10 条，v1.0.16 的回归 + 新增）

| 断言 | NAS 实测 |
|---|---|
| 登录进入工作台 | `#/overview` |
| 页顶有「立即注册」并指向星算注册页 | `{"href":"https://xsai5.xyz/register.html","target":"_blank","visible":true}` |
| 已接入的星算账号显示账号条 | `星算账号已接入 星算AI 余额 — 未取到 刷新余额 充值` |
| 余额给出明确结果 | `—` +「未取到」+ title 里完整上游报错 |
| 页顶「充值」直达钱包页 | `{"href":"https://xsai5.xyz/wallet.html","target":"_blank"}` |
| 弹窗星算卡片「充值」直达钱包页 | `inMetrics: true`，href 同上 |
| 已接入时登录表单默认收起 | `{"formOpen":false}` |
| 「换账号或重新登录」展开并聚焦邮箱 | `{"formOpen":true,"focused":"登录 xsai5.xyz 的邮箱"}` |
| 窄屏 420px 不横向溢出 | `{"overflows":0,"scrollW":420,"vw":420}` |
| 无页面报错 | 空 |

### 余额仍显示「未取到」——不是本次回归

```
没取到余额：Client error '401 Unauthorized' for url
'https://api.xsai5.xyz/v1/dashboard/billing/subscription'
```

NAS 上那把 `xsai_` 密钥从 v1.0.14 起就失效了（连续四版实测 401），本轮仍没重新登录。
失败语义是对的：数字保持 `—`、标注「未取到」、报错可追，没有编造数字，也没把旧值当现值。
余额能真取到的正例在 `2026-12-02-xingsuan-one-click-login/real-account/`（真实账号 `¥6857.74`）。

## 前端回归（16/16 PASS，`regress.mjs` / `regress-result.json`）

未带会话 `/api/assets` → **401**；9 个路由全部渲染（overview / accounts / crawl / assets /
followed-creators / pipeline / models / ai / system）；素材库读到真实存量 **9266**；
诊断接口 200；能力探测接口 200（`transcription`）；无 5xx；无页面报错。

## 升级器边车没跟着升——第五次，同一个根因

升级后 `.env` 是 `PLATFORM_VERSION=v1.0.17` 但 `PLATFORM_UPDATER_VERSION=v1.0.16`，
`platform-updater` 容器仍是 v1.0.16 镜像。这是 v1.0.12 / 13 / 14 / 15 / 16 之后的**第五次**。

已把两个变量都钉到 v1.0.17 并 `docker compose --profile updater pull/up -d` 重建，
复核三个容器全部 v1.0.17。改 `.env` 前备份为 `.env.bak-20261203T…Z`。

> **根因仍未修。** `app/updater/service.py::_do_pin` 只调
> `write_pinned_version(_ENV_FILE, version)`，写的是单个 `PLATFORM_VERSION`；
> `docker-compose.yml:129` 的 updater 镜像标签是
> `${PLATFORM_UPDATER_VERSION:-${PLATFORM_VERSION:-latest}}`，只要 `.env` 里单独钉着旧的
> `PLATFORM_UPDATER_VERSION`，边车就永远原地不动。修法是 pin 时写两个键，或让 `.env`
> 不再单独钉边车版本——**下一版该修的第一件事**。本轮没动，因为它要改 `/compose` 挂载里的
> 运行时行为并重跑升级演练，不该夹在「验完就收工」里。

## 没验到的（如实说明）

- **NAS 上没有跑真实星算账号登录**：账号密码是用户私有的，不写进仓库、日志或截图。
  NAS 侧验的是「新 UI 在场、指向正确、失败语义正确」；余额取到的正例在本地隔离实例。
- **升级器 pin 步骤仍只写一个键**，所以第六次大概率还会发生。
- **tag 复用无法投递代码**这件事只有现象级证据（NAS 回「已是最新」、版本停在 `2d937ea`），
  没有去读升级器的版本比较实现做代码级确认。
