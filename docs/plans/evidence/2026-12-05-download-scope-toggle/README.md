# 「全量 / 增量」下载范围开关 · 真机验收证据

对应总账条目 `SYNC-03`（`docs/known-issues.md`）与 `SYNC-04`（同目录 `../2026-12-05-image-post-reclassify/`）。

验收脚本：`platform-api/scripts/acceptance_download_scope_toggle.py`
本目录产物：`report.json`（39 项检查全 PASS）+ `fc-*.png` / `acc-*.png` 截图。

## 守的是什么

用户的原话，一字不改：

> 全量就是所有视频下载，增量就是从现在开始的新视频下载，做成按钮开关，开是全量关是增量，
> 默认是增量，按照这个改，必须要做到真实接线真实动作。

所以这不是"界面上多了个开关"的验收，要证明三件事：

1. **默认是增量**：开关初始是关的、档位写「增量」、后端 `subscription.only_new == true`；
   而且增量同步真的不碰历史（`queued == 0`、`updated == 0`、历史缺口一条没补）。
2. **点击真的写后端**：点一下 `only_new` 变 `false`（博主页投影成 `full_sync=true`），
   再点回来变回 `true`。博主/订阅/账号级三个写入口都要验证。
3. **全量真的会补下载**：全量同步后 `queued > 0`，历史缺口重新拿到 `media_asset`、
   排进 `download` 队列、worker 真把文件落到磁盘（`playable=true`），
   同步历史抽屉的「补下载」列能看到这个数字。

## 隔离实例怎么起的

**绝不指向 NAS / 生产。** 全部在 `127.0.0.1` 上，数据是 dev 库的克隆：

| 组件 | 取值 |
|---|---|
| 数据库 | `platform_accept`（克隆自 dev，211 条订阅），PG 容器 `127.0.0.1:5433` |
| API | `127.0.0.1:9321`，`PLATFORM_SUBSCRIPTION_SCAN_INTERVAL=0`、`PLATFORM_ACCOUNT_CHECK_INTERVAL=0`（关掉自动调度，避免验收中途被后台同步打乱） |
| worker | `python -m app.workers.runner`，`PLATFORM_DOWNLOAD_JITTER_SECONDS=0`、`PLATFORM_DOWNLOAD_MIN_GAP_SECONDS=0`（否则每个下载之间要随机等，验收跑不完） |
| 前端 | vite `127.0.0.1:5174`，`VITE_API_TARGET=http://127.0.0.1:9321` |
| 素材目录 | `/tmp/xsai-accept-storage` |

**一个坑必须记下来**：`PLATFORM_DATA_DIR` 指向新目录时，程序会在那里**新生成**一把
`secret.key`；而库里的凭证是用原来 `platform-api/data/secret.key` 加密的，于是解密抛
`InvalidTag`。这个异常的消息是空字符串，`run_subscription_sync` 把它包成
`拉取失败: `（后面什么都没有），同步记录里只留下一句空话，非常难查。
本验收的做法是先把真 `secret.key` 拷进隔离 data 目录。这本身是一个可观测性缺口，
已在下面「已知噪音」里记着，没在本轮修。

## 缺口是怎么造的（以及为什么可以造）

"以前同步过、只登记了内容、没有素材行"这个缺口是**造的**：`media_asset` 行被删掉，
`content_item` 保留真实抓取到的元数据（含 `extra.download_url` 直链）。

造的是**前置状态**，不是结果：开关点击、同步、补下载、落库、落盘全是真实动作——
真的调抖动云接口抓 31 条、真的按直链下载、真的写文件到磁盘。

这不是凭空设计出来的场景：NAS 生产库上同类缺口实测 29 条（见 `SYNC-03` 的证据段）。

## 这一轮的实测数字

| 项目 | 值 |
|---|---|
| 增量 run | #45 `fetched=10 added=0 updated=0 queued=0` |
| 全量 run | #46 `fetched=31 added=0 updated=31 queued=3` |
| 补回的素材 | asset 188/187/186，`download_status=done`，`playable=true` |
| 落盘文件 | `养成这7个AI习惯，工作效率提升50%...7690576635892539995.mp4`（20,400,736 B）<br>`Agent的工作边界#agent#大模型#skill#ai_7694634447571837386.mp4`（8,888,822 B）<br>`如何消除AI幻觉...7696085598658614666.mp4`（5,669,615 B） |
| 抽屉行文本 | `12/05 10:12 成功 31 0 31 3 —` / `12/05 10:12 成功 10 0 0 0 —` |
| 收尾恢复 | `only_new=true, sync_videos=false, auto_download=false, enabled=true`（`applied=true`） |

同目录下还有一份 **2,605,647 B 的 `.m4a`**——它不是视频，是抖音图文帖的背景音乐。
第一次跑这份验收时它被当成"视频下载成功"，那正是 `SYNC-04` 的缺陷现场，
见 `../2026-12-05-image-post-reclassify/`。修复后本轮造缺口时只挑 `content_type='video'` 的行。

## 已知噪音（不算缺陷，但要知道）

- 隔离库里 demo 账号（`[DEMO]` 那 6 个）的头像指向假域名 `demo.example.com`，
  头像代理按 SSRF 策略如实回 **422**，浏览器控制台会留 7 条
  `Failed to load resource ... 422`。`acceptance_image_post_reclassify.py` 已把它单列成
  `env_noise`，不混进缺陷判定；`acceptance_download_scope_toggle.py` 不加载这些头像，不受影响。
- 图文帖（`content_type=image`）**不会**被补下载——这是 `SYNC-04` 修复后的正确行为。
  造缺口时务必挑 `content_type='video'` 的行，否则脚本会一直等一个永远不会发生的下载。

## 怎么重跑

```bash
cd platform-api
ACCEPTANCE_BASE=http://127.0.0.1:5174 \
ACCEPTANCE_TOKEN="$(cat /tmp/xsai_accept_token.txt)" \
ACCEPTANCE_CREATOR_SUB_ID=53 \
ACCEPTANCE_ACCOUNT_ID=7 \
ACCEPTANCE_CREATOR_NAME='JC的AI实验室' \
ACCEPTANCE_MISSING_IDS=<逗号分隔的 3 个 video external_id> \
/home/ztb/.venvs/platform-api/bin/python scripts/acceptance_download_scope_toggle.py
```

Playwright 必须用 `/home/ztb/.venvs/platform-api/bin/python`（项目 `.venv` 里没装浏览器）。
