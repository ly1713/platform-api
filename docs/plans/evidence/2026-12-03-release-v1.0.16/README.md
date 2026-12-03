# v1.0.16 发布 + NAS 用户视角升级验收

- **版本**：v1.0.16（用户指定）
- **tag commit**：`2d937eaf9f8d02a1af95f288ea7de1ceb1a2d54f`
- **发布产物**：GitHub Release <https://github.com/ly1713/platform-api/releases/tag/v1.0.16>；
  GHCR `platform-api` 与 `platform-api-updater` 的 `v1.0.16 / v1.0 / v1 / latest`
- **NAS**：`fnos` / `192.168.2.4`，`/vol1/1000/docker/platform-api/src`，Web 端口 9100
- **路径**：v1.0.15 → v1.0.16（**无新迁移**，alembic head 仍是 0036）
- **验收方式**：真实浏览器 + CDP `Input` 域真实鼠标/键盘事件，全程点用户会点的按钮

## 本次发布的内容

用户要求：登录星算之后要有余额显示、要有能打开充值页的按钮，并且**必须**有「立即注册」。

| 位置 | 之前 | 之后 |
|---|---|---|
| 页右上 | 只一条「星算AI 官网」文字链 | 「**立即注册**」主按钮（→ `register.html`）+ 官网文字链 |
| 接入之后页顶 | 还是空登录表单占着版面 | `.xs-account` 条：账号名 + 余额 + 刷新余额 + 充值（→ `wallet.html`），表单默认收起 |
| 供应商弹窗星算卡片 | 只有余额/延迟指标 | 多一个「充值 去官网」指标位（别的供应商没有充值页，不给） |

**充值无法深链到弹窗**：星算的充值按钮是 `wallet.html` 里动态 `import` 的页内弹窗
（`openRechargeModal()`），没有 URL 参数或 hash 入口，`recharge.html` / `topup.html` /
`billing.html` 实测均 404。所以最深只能落到 `/wallet.html`——那一页本身就是「我的余额」页，
充值按钮就在余额旁边。平台有意不保存星算登录态，点过去可能要再登录一次，这段已写成 UI 文案。

## 结论

发布、升级、回归三项全部完成并验证通过。

| 项 | 结果 |
|---|---|
| CI | run `47004380836` success（test 4m12s + build） |
| 镜像 | 两个镜像 `v1.0.16` 均已推 GHCR（amd64 + arm64） |
| Release | 已创建，非草稿非预发布 |
| NAS 版本 | `app_version=v1.0.16`，`commit=2d937ea`（= tag commit），`db_in_sync=true` |
| 数据库 | `db_revision=0036 = db_head=0036`（本次无迁移） |
| 数据 | 升级前后逐项一致：169 / 9399 / 9266 / 9266 / 1231 / 2 / 0 / 0 / 0 / 0 |
| 容器 | api / worker / updater **全部 v1.0.16**（updater 起初漏升，已修，见下） |
| 备份 | 升级前自动备份 `backup-v1.0.16-20261203T005013Z.tar.gz` |
| 新 UI 验收 | **10/10 PASS**（`feature-result.json`） |
| 前端回归 | **16/16 PASS**（`regress-result.json`） |

## 本次升级通过浏览器点的路径

登录 → 系统设置 → 版本与升级 → 检查更新（发现 v1.0.16）→ 升级到 v1.0.16
→ 确认框「开始升级」→ 页面显示升级成功。

服务在 00:54 短暂不可用（容器重建），00:54:26 起 `/api/system/version` 稳定返回
`v1.0.16` + `commit=2d937ea`。

## 新 UI 验收（10/10 PASS，`feature.mjs` / `feature-result.json`）

| 断言 | NAS 实测 |
|---|---|
| 登录进入工作台 | `#/overview` |
| 页顶有「立即注册」并指向星算注册页 | `{"href":"https://xsai5.xyz/register.html","target":"_blank","visible":true}` |
| 已接入的星算账号显示账号条（余额区在场） | `星算账号已接入 星算AI 余额 — 未取到 刷新余额 充值` |
| 余额指标给出明确结果 | `—` +「未取到」+ title 里完整上游报错 |
| 余额旁「充值」直达钱包页 | `{"href":"https://xsai5.xyz/wallet.html","target":"_blank"}` |
| 供应商弹窗星算卡片有「充值」 | 两行供应商里星算那张有，href 同上 |
| 已接入时登录表单默认收起 | `{"formOpen":false}` |
| 「换账号或重新登录」展开并聚焦邮箱 | `{"formOpen":true,"focused":"登录 xsai5.xyz 的邮箱"}` |
| 窄屏 420px 不横向溢出 | `{"overflows":0,"scrollW":420,"vw":420}` |
| 无页面报错 | 空 |

### 余额在 NAS 上显示「未取到」——这不是本次回归

title 里的完整报错是：

```
没取到余额：Client error '401 Unauthorized' for url
'https://api.xsai5.xyz/v1/dashboard/billing/subscription'
```

NAS 上那把 `xsai_` 密钥从 v1.0.14 起就已失效（连续三版实测都是 401，v1.0.14/v1.0.15
的记录里已写明），本轮没有重新登录，所以余额取不到。**这恰好验证了失败语义是对的**：
数字保持 `—`、明确标注「未取到」、报错可追——没有编造一个数字，也没有把上一次的数当成现值。

余额能真的取到这件事，已在本地隔离实例上用**真实星算账号**验过：
`¥6857.74`，见 `docs/plans/evidence/2026-12-02-xingsuan-one-click-login/real-account/`。

## 前端回归（16/16 PASS，`regress.mjs` / `regress-result.json`）

未带会话 `/api/assets` → **401**；9 个路由全部渲染（overview / accounts / crawl / assets /
followed-creators / pipeline / models / ai / system）；素材库读到真实存量 **9266**；
诊断接口 200；能力探测接口 200（`transcription`）；无 5xx；无页面报错。

## 升级中被发现并修掉的问题：updater 边车没跟着升（第四次）

升级后 `.env` 是 `PLATFORM_VERSION=v1.0.16` 但 `PLATFORM_UPDATER_VERSION=v1.0.15`，
`platform-updater` 容器仍是旧镜像。**这是 v1.0.12、v1.0.13、v1.0.14、v1.0.15 之后的第四次**
——升级器只改 `PLATFORM_VERSION`，边车变量单独钉着就不会动。

已把 `.env` 两个变量都钉到 v1.0.16 并 `docker compose --profile updater pull/up -d` 重建，
复核三个容器全部 v1.0.16。修改前备份了 `.env.bak-20261203T0855Z`。

> **根因没修，这是本轮最该记的一点。** `app/updater/service.py::_do_pin` 只调
> `write_pinned_version(_ENV_FILE, version)`，写的是单个 `PLATFORM_VERSION`。
> 只要 `.env` 里存在 `PLATFORM_UPDATER_VERSION` 旧值，边车每次都会原地不动。
> 正确修法是 pin 步骤同时写两个键（或让 `.env` 不再单独钉边车版本）。
> 本轮没动升级器代码——那需要改 `/compose` 挂载里的运行时行为并重跑升级演练，
> 不适合在「验完就收工」的脚步里夹带；已列进「下一版该修的」。

## 发布后发现并修掉的 UI 缺陷（已在同版本内修正）

NAS 截图 `shots/04-provider-dialog.png` 暴露：星算卡片右下操作区有 6 个按钮
（充值/测试连接/读取模型/编辑/停用/删除），720px 宽放不下，「充值」被挤到单独一行，
看起来像没对齐的意外。

修法不是把弹窗加宽，而是**把充值挪到余额旁边**——语义上它本来就属于「钱」那块，
而且那排指标位只有两个，不缺空间。改完在本地隔离实例上量了坐标：

```
余额 top=334 / 延迟 top=334 / 充值 top=334     ← 同一排、同一基线
actionRows = 1                                 ← 右侧操作区回到单行
```

截图 `/tmp/xsui2/02-dialog.png` 已随本轮清场删除，判据是上面这组坐标 + `actionRows=1`。

## 没验到的（如实说明）

- **NAS 上没有跑真实星算账号登录**：账号密码是用户私有的，仓库里不该有；余额取到的
  正例只在本地隔离实例上验过。NAS 侧验的是「新 UI 在场、指向正确、失败语义正确」。
- **升级器 pin 步骤仍然只写一个键**，所以第五次大概率还会发生。根因已写进上一节。
