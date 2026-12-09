# MCP 试搜 / 已采集内容列表 —— v1.0.33 NAS 验收

- 时间：2026-12-09 03:04–03:40 UTC（构建）+ 03:20–03:40（NAS 升级与验收）
- 版本：v1.0.33（`git_commit=a7e3f7d35963af9162f778a9e8938b117e42e252`）
- 起因：用户问「这个搜索接口 MCP 是否可以调用呢」→ 结论是**不能拿到结果**，
  随后要求「加，并且必须要保证 MCP 可以拿到结果」。

## 改了什么

| 工具 | 路径 | 作用 |
|---|---|---|
| `search_platform` | `GET /api/skills/crawl-tasks/search` | 试搜，**直接把平台搜索结果返回**，不落库、不建任务、不下载 |
| `list_crawled_contents` | `GET /api/skills/crawl-tasks/contents` | 列出已采集入库内容（`source_kind='crawl'`），没有素材行也能查到 |

两者同时挂在 admin REST（`/api/crawl-tasks/*`）与 `sk-` Key（`/api/skills/*`），
登记在 `app/core/agent_manifest.py::SKILL_TOOLS`，MCP 侧是 `mcp_server/server.py`
的薄封装。

## 为什么必须补（原缺陷的真实证据）

`search_assets` 是 `media_asset JOIN content_item` 的**内连接**：

- 本次验收任务 `to_candidate=false` 跑完，`fetched=5 / added=5`，
  `list_crawled_contents` 拿回 5 条；
- 同平台 `search_assets` 返回 `count=0`，交集 0 条（见 `contents_*.json`
  里的 `search_assets_count` / `search_assets_overlap`）；
- 库里另有 144 条订阅来源的 `content_item` 没有 `media_asset` 行，在那个视角下同样不可见。

也就是说：想「看一眼平台上有什么」，以前必须建任务 → 跑 worker → 开
`to_candidate=true` → 等视频下完，才能在素材库里翻到。

## 验收证据（全部走真实 MCP 协议 `tools/call`）

脚本：`scripts/acceptance_mcp_keyword_search.py`、`scripts/acceptance_mcp_crawled_contents.py`

| 场景 | 端点 | 结果 | 原始文件 |
|---|---|---|---|
| 试搜（不落库） | 局域网 `http://192.168.2.4:9101/mcp` | 9/9 通过，返回 5 条真实标题+BV 号 | `lan.json` |
| 试搜（不落库） | 公网 `https://mcp.xsai5.xyz/mcp` | 9/9 通过，返回 3 条 | `public.json` |
| 建任务→跑 worker→取结果 | 局域网 | 13/13 通过，`fetched=5 added=5`，取回 5 条 | `contents_lan.json` |
| 建任务→跑 worker→取结果 | 公网 | 13/13 通过，`fetched=5 added=5`，取回 5 条 | `contents_public.json` |

试搜返回的真实样例（局域网，关键词「露营」）：

```
连续四天暴雨露营 | 自然ASMR                                  play=59852    BV18hhq6vES4
大暴雨天，载着几十万的奢华装备，在野外露营是一种什么体验        play=1113907  BV1cXNW6XEeC
连续7天暴雨露营！倾盆大雨+雷暴不断，这一次露营爽透了            play=13807    BV1UdCTzFE4e
【露营拒绝假精致】新手露营，如何花最少的钱体验一次超棒的露营？    BV12Y4y1v7BP
【4K】放松解压：下雨天大姐姐在森林营地搭汽车帐篷舒适露营☔       BV1ditreqEFu
```

`list_crawled_contents` 返回的 5 条：标题、BV 链接、作者、播放/点赞都在，
`has_asset=[false,false,false,false,false]`——正是原缺陷里看不见的那批内容。

## 鉴权边界（公网端点）

```
POST /mcp  无 Authorization            -> 401
POST /mcp  Bearer sk-invalid-xxx       -> 401
POST /mcp  Bearer <有效 read Key>      -> 200
```

审计日志 `api_call_log` 里 `search_platform` / `list_crawled_contents` 均有记录，
与 `search_assets` 走同一套 Key 校验与限流。

## 回归

| 项 | 结果 |
|---|---|
| MCP 工具总数 | 49 → 51（新增 2 个，无删除） |
| 老工具 `list_accounts` / `get_analytics` / `list_subscriptions` | 均正常返回 |
| resources 3 条 | 字符数 1134 / 399 / 402，与 v1.0.32 一致 |
| 主栈 `/healthz` | 200 |
| `/api/system/version` | `v1.0.33` / `db_revision=0039` / `db_head=0039` / `db_in_sync=true` |
| 全量测试 | 1783 passed, 2 skipped |
| 前端类型 | `web/src/api.generated.ts` 已重新生成（+99 行） |

## 过程里的坑（都会误导后来人，记下来）

1. **`create_crawl_task` 返回的是 `task_id`，不是 `id`。** 脚本按 `id` 读拿到 0，
   看起来像「建任务失败」，实际任务已建成（留下一条孤儿任务，已删）。
2. **MCP SDK 把裸 list 拆成多个内容块。** `list_crawl_runs` 返回裸 list，
   每个元素一个 `content` 块；「只取第一个块当整体」会丢掉大部分记录，
   而「没有 `items` 键的 dict 就丢弃」会把一条记录整块扔掉。验收脚本先踩了后者，
   表现是「run 明明 success，读出来是空」。
3. **`worker_concurrency=2` 被两条长转录占满时，`crawl` 优先级再高也轮不到。**
   NAS 上那两条转录各跑了近两小时。为了不做一次验收就杀掉用户正在跑的任务，
   验收用了一个 `job_types=["crawl"]` 的一次性 worker（复用 runner 的 handler 与
   `queue.complete` / workflow 步 / 素材状态投影，跑完即退）。
   **这是验收手段，不是产品行为**——正式 worker 的并发策略本次没有改动。
4. **MCP 边车容器需要 healthcheck 到 `healthy` 才开始监听**，升级后立刻连会
   connection refused，别误判成「挂了」。

## 清理

- 验收产生的 `crawl_task` / `crawl_run` / `content_item(source_kind='crawl')` /
  `content_metric_snapshot` / `crawl` 队列行全部删除（终态：各表 0 行）；
- `api_call_log` 里本次验收的 66 条调用记录已删；
- 临时 worker 脚本与容器已移除（`docker ps -a` 无 `acc-*`）；
- 无新增素材行、无新增下载文件。

## 未验证到的

- **试搜在其它四个平台（douyin / xhs / kuaishou / zhihu）没有真机跑过。**
  只验了 bilibili。代码走的是同一个 `crawler.search` 分支，但那四个平台需要
  运行时签名/受管浏览器，路径不同，不能从 bilibili 通过就推断它们也行。
- **公网到 NAS 走的是香港 SSH 反向隧道**，本次验收期间链路正常；链路本身的
  稳定性不在本次改动范围内。
