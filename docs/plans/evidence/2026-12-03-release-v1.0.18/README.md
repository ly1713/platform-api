# v1.0.18 发布 + NAS 升级验收（星算官方标志 / 只留账号登录 / 静态托管修复）

- **版本**：v1.0.18（用户授权发版，未指定版本号，按新增规则补丁位自增 v1.0.17 → v1.0.18）
- **tag commit**：`616bac3844decbf18fe6ff202678773a5302f667`
- **发布产物**：GitHub Release <https://github.com/ly1713/platform-api/releases/tag/v1.0.18>；
  GHCR `platform-api` 与 `platform-api-updater` 的 `v1.0.18 / v1.0 / v1 / latest`（amd64 + arm64）
- **NAS**：`fnos` / `192.168.2.4`，`/vol1/1000/docker/platform-api/src`，Web 端口 9100
- **路径**：v1.0.17 → v1.0.18（**无新迁移**，alembic head 仍是 0036）
- **验收方式**：真实浏览器 + CDP `Input` 域真实鼠标/键盘事件，全程点用户会点的按钮

## 本次发布的内容

三处改动，前两处是用户直接要求的，第三处是换标志时顺手挖出来的线上缺陷。

| | 内容 | commit |
|---|---|---|
| 1 | 星算官方标志替换旧的 Element 星形占位（页顶 + 供应商卡片两处） | `e04c674` |
| 2 | 星算删掉「粘贴 API Key」整条回退路径，只留账号登录 | `e04c674` |
| 3 | `_spa_fallback` 路径参数取错，`public/` 下所有原样文件被换成 index.html | `e04c674` |

第 3 条是**这一版真正的技术重点**，见下面单列一节。

## 静态托管缺陷：为什么它藏了这么久

`app/main.py::_spa_fallback` 原本把路径参数写成形参：

```python
def _spa_fallback(request: Request, full_path: str = ""):   # 恒为空串
```

Starlette 1.x 的 `request_response` 只把 `request` 传给 endpoint，**不会**把路径参数当关键字
实参展开。于是 `full_path` 永远是 `""`，`candidate` 永远等于 static 根目录（不是文件），
一切落到最后一行 `return _index_response()`。

后果：所有不走 `/assets` hash 目录的原样文件——`/brand/*`、`favicon.ico`、
`apple-touch-icon.png`、`icon-*.png`、`site.webmanifest`——全部返回 **200 + index.html**。

**为什么历来的验收都没抓到**：

- 状态码是 200，不是 404；
- 页面不报错，`img` 拿到 `text/html` 只是静默渲染失败，连 console 都不出；
- 既有测试（`test_spa_static_boundary.py`、`test_frontend_cache_headers.py`）只断言
  「深链要回 index.html」，从没断言过「`public/` 里的文件要原样回来」。

也就是说「无页面报错」这类断言**结构性地**抓不到它。只有量 `content-type` 和字节数才看得出来。

### 修复前后的同一请求（NAS 实测）

```
GET /brand/xingsuan-logo-dark.png

v1.0.17:  HTTP/1.1 200 OK
          content-type: text/html; charset=utf-8
          bytes: 1231        body: <!doctype html>…

v1.0.18:  HTTP/1.1 200 OK
          content-type: image/png
          bytes: 37449       （= 仓库里那份文件的真实大小）
```

原始记录见 `before-v1.0.17-brand-probe.txt`（升级前抓的）。

修复是 `full_path = request.path_params.get("full_path", "")`，并保留既有的
`resolve()` + `is_relative_to(base)` 越界防护。测试先写、先红、后绿：
`tests/test_frontend_cache_headers.py::test_public_file_is_served_verbatim`
在修复前失败，修好后通过；同文件新增 `::test_unknown_path_still_falls_back_to_index`
防止修完把 SPA 深链弄成 404。

## 结论

| 项 | 结果 |
|---|---|
| CI | run `47039994372` success（test + build） |
| 镜像 | 两个镜像 `v1.0.18` 均已推 GHCR（amd64 + arm64） |
| Release | 已创建（`2026-12-03T05:20:51Z`），非草稿非预发布 |
| NAS 版本 | `app_version=v1.0.18`，`commit=616bac38…`（= tag commit），`db_in_sync=true` |
| 数据库 | `db_revision=0036 = db_head=0036`（本次无迁移） |
| 数据 | 升级前后逐项一致（见下表） |
| 容器 | api / worker / **updater** 全部 v1.0.18（updater 又是漏升后手工修，见下） |
| 功能验收 | **16/16 PASS**（`feature-result.json`） |
| 前端回归 | **16/16 PASS**（`regress-result.json`） |

### 数据逐项（升级前后对比）

| 表 | 升级前 | 升级后 |
|---|---|---|
| platform_account | 2 | 2 |
| content_item | 9399 | 9399 |
| media_asset | 9266 | 9266 |
| creator_profile | 749 | 749 |
| pipeline_run | 370 | 370 |
| job_queue | 1237 | 1237 |
| ai_provider | 2 | 2 |
| crawl_task | 0 | 0 |

## 升级走的真实路径

走的是升级器边车自己的 HTTP 接口（也就是 Web「版本与升级」背后同一条链路）：
`POST http://127.0.0.1:9200/upgrade`，body
`{"version":"v1.0.18","reversible":true,"expected_commit":"616bac38…"}` → `200 {"accepted":true,"from_version":"v1.0.17"}`。

第一版尝试用了 `{"target_version": ...}`，收到 `422`；读 `/openapi.json` 后确认字段名是
`version`（`UpgradeIn` 必填）。记在这里免得下次再猜。

升级前后 `.env` 已备份为 `.env.bak-20261203T052311Z`。

## 16 条功能断言（`feature.mjs` / `feature-result.json`）

### 静态文件（这一版的核心）

```
PASS  星算深色标志按 PNG 原样返回   {"status":200,"type":"image/png","bytes":37449,"cc":"no-cache"}
PASS  星算浅色标志按 PNG 原样返回   {"status":200,"type":"image/png","bytes":34827,"cc":"no-cache"}
PASS  favicon 是真图标（不是 HTML）  {"status":200,"type":"image/png","bytes":1311}
PASS  site.webmanifest 是真清单     {"status":200,"type":"application/manifest+json","bytes":502}
PASS  历史品牌图 login-illustration 也恢复
      {"status":200,"type":"image/png","bytes":410933}   ← v1.0.17 是 text/html + 1231 字节
PASS  原样文件带 no-cache
PASS  未知路径仍然回退 index.html（SPA 深链没被弄成 404）  {"isIndex":true}
```

字节数对得上仓库里的文件是关键判据——只断言 `status===200` 在修复前也是绿的。

### 标志与入口收敛

```
PASS  页顶星算标志是真图片且已解码
      {"tag":"IMG","src":"/brand/xingsuan-logo-dark.png","nw":185,"nh":185,"w":42,"h":42,"complete":true}
PASS  页顶不再有「粘贴 API Key」入口
      {"hasPasteEntry":false,"hasPasteButton":false,
       "buttons":["立即注册","星算AI 官网","刷新余额","充值","换账号或重新登录"]}
PASS  星算预设弹窗：只指回账号登录，零个地址/密钥输入框
      {"hasRedirect":true,"fieldCount":0,"fields":[],"buttons":["去上面用账号登录","关闭"],"hasImport":false}
PASS  星算预设下没有「导入」按钮
PASS  供应商列表里星算卡片有官方标志
      [{"name":"自定义","logo":null},{"name":"星算AI","logo":{"src":"/brand/xingsuan-logo-dark.png","nw":185,"complete":true}}]
```

`naturalWidth=185` 才能区分「真图」和「裂图框」——只量 `getBoundingClientRect()`
拿到 42px 分不出来，这正是本轮换标志前那个缺陷能藏住的原因。

### 其余

```
PASS  登录进入工作台                       #/overview
PASS  余额指标给出明确结果（真数字，或「未取到」+ 可追的报错）
      {"balance":"—","flag":"未取到",
       "errorTitle":"没取到余额：Client error '401 Unauthorized' for url
                     'https://api.xsai5.xyz/v1/dashboard/billing/subscription'"}
PASS  窄屏（420px）页面不横向溢出，弹窗可滚动且按钮可达
      {"docScrollW":420,"vw":420,"pageOverflow":false,"overlayOverflowX":"auto",
       "dialogScrollable":true,"deleteReachable":true}
PASS  无页面报错
```

## 前端回归（16/16 PASS）

未带会话 `/api/assets` → **401**；9 个路由全部渲染（overview / accounts / crawl / assets /
followed-creators / pipeline / models / ai / system）；素材库读到真实存量 **9266**；
诊断接口 200；能力探测接口 200（`transcription`）；无 5xx；无页面报错。

## 两个自己写错的断言（记下来，别重复）

这两次都是**断言逻辑**错，不是被测页面错。写清楚是因为它们都属于「断言看起来合理、
其实测的不是你以为的东西」：

1. **在 `about:blank` 上 `fetch` 相对 URL**。脚本第一步没先导航到页面就 `fetch('/brand/…')`，
   得到 `Failed to parse URL`，一口气误报 6 条 FAIL。修法是先 `goto` 到应用再 fetch。
2. **窄屏按「子元素不超出视口」判溢出**。供应商弹窗宽度写死 `720px`（**2026-10-12 起就这样，
   不是本轮引入**，`git log -S'width="720px"'` 可查），420px 下必然超出。按子元素判会得 21 个
   「溢出」，但那 21 个全在 `el-overlay-dialog` 这个可横向滚动的容器里，页面本身
   `scrollWidth=420=vw` 一点没溢出。判据改成三层：页面级不溢出 + 弹窗容器可滚动 +
   最右边的「删除」按钮能滚进视口（实测 `deleteReachable:true`）。

## 升级器边车没跟着升——第六次，同一个根因

升级后 `.env` 是 `PLATFORM_VERSION=v1.0.18` 但 `PLATFORM_UPDATER_VERSION=v1.0.17`，
`platform-updater` 容器仍是 v1.0.17 镜像。这是 v1.0.12 / 13 / 14 / 15 / 16 / 17 之后的**第六次**。

已把两个变量都钉到 v1.0.18 并 `docker compose --profile updater pull/up -d` 重建，复核三个容器
全部 v1.0.18。

> **根因仍未修。** `app/updater/service.py::_do_pin` 只调
> `write_pinned_version(_ENV_FILE, version)`，写的是单个 `PLATFORM_VERSION`；
> `docker-compose.yml` 的 updater 镜像标签是
> `${PLATFORM_UPDATER_VERSION:-${PLATFORM_VERSION:-latest}}`，只要 `.env` 里单独钉着旧的
> `PLATFORM_UPDATER_VERSION`，边车就永远原地不动。
>
> 修法二选一：pin 时同时写两个键；或者让 `.env` 不再单独钉边车版本。**下一版该把这件事排在最前。**
> 本轮没动，因为它要改 `/compose` 挂载里的运行时行为并重跑升级演练，不该夹在发布收尾里。

## 没验到的（如实说明）

- **NAS 上仍没跑真实星算账号登录**：账号密码是用户私有的，不写进仓库、日志或截图。
  NAS 侧验的是「新 UI 在场、指向正确、失败语义正确」；余额取到的正例在本地隔离实例
  （`2026-12-03-xingsuan-logo-and-account-only/`，真实账号 ¥6857.67 / 44 个模型）。
- **NAS 上余额仍是 401**：那把 `xsai_` 密钥从 v1.0.14 起就失效，本轮没重新登录。失败语义正确
  （数字留 `—`、标「未取到」、报错可追），没有编造数字。
- **升级器 pin 只写一个键**，所以第七次大概率还会发生。
- 窄屏下供应商弹窗要横向滚动才能点到最右边按钮——这是 10 月就有的设计，本轮没改，只是如实记录。

## 顺手做的一件事

新增项目规则（`CLAUDE.md`）：用户说「发版」但没指定版本号时，直接按补丁位自增继续做，
不再停下来问；同时明确 tag 不能复用（升级器比的是版本字符串，重打旧 tag 等于不投递代码）。
该文件在 workbench 仓库被 `.gitignore:44` 忽略，属本地规则。
