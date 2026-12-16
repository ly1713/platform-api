# 全量修复方案：统一架构（2026-12-16）

对应审查报告：`docs/plans/2026-12-16-full-module-audit.md`（17 条 P1、42 条 P2、21 条 P3，无 P0）。

目标：把 80 条发现按**根因**收敛成 8 个统一机制，一次建成、全量覆盖，不按条目打补丁。
约束：复用现有轮子（egress、media_signature、workflow_engine、queue、events、generated API、PagedBar、SafeHtml、Element Plus、updater engine、alembic）；一个概念只保留一个实现；被替代的旧路径直接删除，不留双轨。

---

## 一、原则

1. **单一所有权**：出站请求、任务终态、外部进程、账号身份、嵌入规格、发布/备份动作，各只有一个模块拥有。
2. **不变量下沉**：能用数据库约束（部分唯一索引）和类型契约（Pydantic / dataclass）表达的，不靠应用层“先查后写”。
3. **顺序固定**：先落库再 claim；队列登记成功后再置 pending；版本 pin 放在健康检查通过之后；服务端凭据只发往与它绑定的地址。
4. **外部边界统一入口**：所有出站 HTTP 走 egress，所有外部进程走 proc，所有模型调用走模型运行时，所有平台请求走平台适配层，所有发布/备份动作走 ops。
5. **删旧不留双轨**：新机制上线即删除被替代的分支（见每节“删除/合并”）。
6. **护栏测试随机制交付**：每条根因配一个边界测试或不变式测试，防止回归时再长出补丁。

---

## 二、根因归纳

| 根因 | 表现（代表发现） | 数量 |
|---|---|---|
| R1 权限策略与出站边界散落 | operate 越权取密钥、provider SSRF、CGNAT 漏判、MCP scope/端口、文章图片 HMAC、登录预算 | 7 |
| R2 模型能力不进运行请求且模型运行时无类型契约 | temperature 被忽略、manual_override 失效、目录无负缓存、timeout 透传 | 4 |
| R3 任务、工作流、素材、告警的状态由多处各自收尾 | 判死任务不关步骤、外部拆解步骤误 DONE、analyze 永久 pending、告警按 job.id 去重、prefilter 统计被覆盖、停机 cancel 后卡 30 分钟、重新下载失败清空文件 | 7 |
| R4 去重靠 payload 哈希，并发靠先查后写 | 同步/下载双跑、工作流双 run、订阅 500、关注刷新 500、认领竞态、upsert 竞态、导入并发 500 | 8 |
| R5 阻塞调用、超时、临时文件、内存无统一执行底座 | ffmpeg 冻结事件循环、DASH 无超时、Range 全量进内存、转录管道死锁、inline/cover 残留、文件名覆盖、browser_qr 会话泄漏 | 7 |
| R6 身份与状态机没有原子转移 | 重扫改 external_id、QR 先 claim 后验活、QR 过期不认验证码延长、已删账号未过滤、抖音手动身份为空、探测误杀 queued | 6 |
| R7 平台、模型、外部契约靠散落 dict 判断 | 平台状态码被吞、拆解文档非 dict 500、外部理解缺字段、非标准响应崩溃、星算按 base_url 认领、多P 忽略失败 | 6 |
| R8 检索、存储、查询层缺少单一模型 | 嵌入维度不匹配静默 0 分、批量刷新漏 rn==1、语义索引不保鲜、报告全量 ORM、N+1、索引雷群、单例订阅查询不规范、SSE 全量回放 | 8 |
| R9 前端每页手写 busy/轮询/复制/分页/事件 | 回车双提交、检测模型弹错窗、复制假成功、双建 Key、轮询闪烁、调用日志只 100 条、SSE 只 Pipeline 监听 | 15 |
| R10 运维动作在 bash 与 Python 两套实现且顺序错误 | 先 pin 后验、local 停不掉 systemd、env.example 关前端、WAL 热拷贝、trap 删原数据、tar 路径、sha256sum | 12 |

---

## 三、统一架构

### M1 访问控制与出站边界

**现状问题**：每个路由自己写 `require_admin_or_scope(...)`；`preview-models` / `import-models` 允许“已存密钥 + 调用方 base_url”；`model_protocols` 和下载器直连 httpx，绕过 `egress`；`egress._is_public_ip` 没查 `is_global`；文章图片签名另写一套硬编码 HMAC。

**统一设计**

1. `app/core/authz.py`（薄层，复用 `app/core/security.py` 的 scope 解析与 `require_admin_or_scope`）
   - `Action` 枚举 + `POLICY: dict[Action, frozenset[str]]`，所有路由只声明 `Depends(require(Action.XXX))`，不再在路由体里判断 scope。
   - `Action` 覆盖：`PROVIDER_READ`、`PROVIDER_MANAGE`（含创建、改 base_url、写密钥、preview、import、删除）、`MODEL_ASSIGN`、`PROBE_RUN`、`AGENT_BREAKDOWN`、`AGENT_UNDERSTAND`、`CRAWL_RUN` 等。
   - 凭证类动作统一要求 `admin`；`operate` 只能使用已分配的槽位调用模型，不能读取或改写供应商凭证。
   - 默认拒绝：路由未声明 Action 视为构造错误，由测试发现。

2. 凭据与地址绑定（放在 `app/services/model_access_service.py`，与 Provider 模型同一个模块）
   - 不变量：**一把已存密钥只允许发往它保存时的 `base_url`（规范化后精确相等）**。
   - `preview-models`：要么传新 `api_key`（同时可传任意 base_url 测试），要么用已存 provider（此时不接受 base_url 覆盖）。
   - `import-models`：改 `base_url` 或 `protocol` 必须同时提供新 `api_key` 并先验证通过；不允许“保留密钥只换地址”。
   - 建立 `ProviderBinding` 概念：`(provider_id, normalized_base_url, key_fingerprint)`，换绑定等于换密钥。

3. `app/core/egress.py` 扩展为唯一的出站入口（不新建模块）
   - `is_public_ip` 改为 `ip.is_global and not ip.is_multicast`，覆盖 CGNAT `100.64.0.0/10` 和元数据地址。
   - 新增 `async request(method, url, *, purpose, ...)` 与 `async stream(...)`：DNS 解析后校验并**固定 IP**、每一跳重定向重新校验、限制响应体上限、错误不外泄上游正文。
   - `build_url(base, path)` 用 `urllib.parse` 拼路径，禁止字符串拼接造成 `?` 吞路径。
   - 迁移：`model_protocols` 的 LLM/模型清单请求、`fetch_image`、平台 API 请求全部改用 egress；保留 `purpose` 策略表。
   - 本地回环调用（MCP 自调）单独走 `internal_request`，端口取配置而非 Host 头。
   - 架构测试：除 `app/core/egress.py` 外，仓库内禁止直接构造 httpx 客户端。

4. 文章图片签名并入 `app/core/media_signature.py`（派生密钥 + 过期 + 绑定资源），删除 `security.py` 里的硬编码 HMAC。

5. 登录预算改为“失败才计数、成功即清空、按身份 + IP 双桶、信任代理配置”，实现仍留在 `app/core/security.py`。

**删除/合并**：`_sensitive("operate")` 的凭证端点语义；`model_protocols` 自建 httpx 客户端与错误回显；字符串拼 URL；`_ARTICLE_IMAGE_KEY`。

**覆盖**：SEC1、SEC2、SEC3、SEC4、SEC5、SEC6、SEC7、MOD1、MOD2。

---

### M2 任务执行与工作流生命周期

**现状问题**：runner 成功/失败、janitor 判死三处各自决定任务终态；只有 runner 会关工作流步骤；去重 key 是 payload 的 sha256；工作流引擎与 handler 都能决定“外部执行”步骤的收尾；活动 run 没有唯一约束；告警按 job.id 去重。

**统一设计**

1. `app/core/job_specs.py`：任务类型注册表
   - `JobSpec(job_type, payload_model, dedup_fields, lane, cancellable, outcome_hooks)`。
   - `queue.enqueue()` 只接受 `job_type + payload`，按 `payload_model` 校验，`dedup_key` 只由 `dedup_fields` 计算：
     - sync：`("subscription_id",)`（force 不参与去重，只进 payload）
     - download：`("asset_id",)`（quality 不参与）
     - embed：`("asset_id",)`
     - 其他任务按业务主键声明。
   - 删除 `dedup_key = sha256(整个 payload)` 的默认逻辑。

2. `app/core/queue.py` + `app/workers/runner.py`：唯一终态出口 `finalize_job(job, outcome)`
   - 结果枚举：`succeeded / failed / stale / cancelled`；attempts 重试逻辑只在 queue 里。
   - runner 成功、runner 异常、janitor `reset_stale_running` 判死，三条路径都调同一个 `finalize_job`。
   - `finalize_job` 按 JobSpec 的 hooks 依次调用：`workflow_engine.complete_step(job)`、`asset_state.reconcile_job_terminal(job, outcome)`、`alerts.report_outcome(job, outcome)`、outbox 事件发布。
   - `asset_state` 对账覆盖 `download/transcribe/analyze/understand` 全部状态字段。
   - 进程启动时立即回收“无人持心跳”的 running 行（不等 30 分钟）。

3. 取消语义
   - `runner` 停机：先置停止标志，给 handler 传入 `CancelToken`，等待宽限期；超时才取消，且由 `finalize_job(outcome="requeue")` 把任务放回队列。
   - handler 不再自行 `CancelledError` 逃逸留下 running 行。

4. 工作流闸门声明化（`app/services/workflow_engine.py`）
   - 步骤定义写明 `executor: internal | external`。`_queue_ready_steps` 对所有步骤统一调用 `gate_step(step)`。
   - `external` 步骤由引擎统一 `park`：状态 `waiting_external`，清空 `job_id`，写 park 记录（复用 `_park_understand_external`，推广为 `_park_external_step`）。
   - 删除 `handlers.py` 里 breakdown 的外部短路返回成功分支；外部执行只由 `prepare_external` / 认领/回传接口驱动，回传后由 `finalize_job` 关闭 park 步骤。
   - `understand` 与 `breakdown` 共用同一闸门，不再各写一套。

5. 工作流 run 幂等
   - DB：活动 run 部分唯一索引 `(asset_id, kind) WHERE status IN ('queued','running')`（迁移前先清理重复数据）。
   - `workflow_engine.register_workflow` 改为 `get_or_create_active_run` 单事务；步骤按 `(run_id, step)` 定位，`complete_step` 校验 `job_id` 属于该 run。
   - 队列登记与 run 创建在同一事务：登记失败不留下 RUNNING 步骤。

6. handler 契约
   - handler 返回类型化 `JobResult(ok, error, outputs)`；不再在失败路径写素材字段。
   - 素材字段只在 `commit_asset_outputs(asset_id, outputs)` 中、且 `ok` 为真时更新（修复重新下载失败清空 `video_file`）。
   - 多 P 下载返回 `parts: list[PartResult]`，按页汇总成功/失败，部分失败按契约判失败并跳过已成功页。

7. 告警业务键
   - `alerts.report_outcome(job, outcome)` 按 `(rule, entity_type, entity_id)` 去重与消解，不再用 `job.id`；数据库加活动告警部分唯一索引，复用 M6 的 upsert。

8. 事件发布
   - `finalize_job` 写 outbox 时附带 `resource / resource_id / job_id`，供 M7 前端按资源失效；游标与回放策略见 M7。

**覆盖**：PIP1、PIP4、PIP5、PIP9、PIP10（服务端）、PIP11、PIP12、ACC2、AST2、AST7、AST8。

---

### M3 阻塞工作执行底座

**现状问题**：asyncio 事件循环里直接跑 ffmpeg；多个模块各自 `subprocess.run`/`Popen` 且无超时；临时文件散在素材目录；文件名在两处各截断一次；Range 分片整块读进内存。

**统一设计**

1. `app/core/proc.py`：唯一外部进程入口
   - `async def run_tool(args, *, timeout, cwd=None, cancel=None, max_output=...) -> ToolResult`：`asyncio.create_subprocess_exec`，并发排空 stdout/stderr（有上限），超时或取消时 kill 进程组，返回退出码与截断日志。
   - 禁止在 `app/services`、`app/workers`、`app/modules` 中使用阻塞的 `subprocess.run`/`Popen` 或在事件循环里跑长任务；架构测试扫描。
   - 迁移：`media_download` 的 ffmpeg 合并、`transcription`、`understand_service` 切块、`video_signals` 全部改走 `run_tool`；`understand_service` 的同步函数改异步。
   - 取消令牌一路传到 `run_tool`，取消即 kill。

2. `app/core/workspace.py`：任务工作区
   - `JobWorkspace(job_id, asset_id)`：临时文件统一放系统临时根下（可配置），`async with` 结束必删。
   - 派生文件（封面、内联预览、切块）移出素材数据目录：封面放现有 `_cover_cache_dir()` 管理的缓存目录，内联视频放工作区；`StoragePaths` 统一给出 data root / cache root / workspace root。
   - 删除 `understand_service` 里 `_inline/inline.mp4`、`_cover/cover.*` 在素材目录内自建自清的散落逻辑；`storage_lifecycle` 的孤儿扫描只扫 data root + 缓存管理目录。

3. 文件名唯一预算 `app/modules/media_naming.py`
   - `build_media_filename(title, *, cid, part=None, ext) -> str`：一次分配字节预算，先保住 `_{cid}` 与 `_pN` 后缀，再截标题，按组件清洗（只清洗、不再截断）。
   - 删除 `handlers._download_output_name` 与 `media_download._safe_name` 两处截断，只留这一处。

4. 流式下载与内存
   - `media_download` 的 Range 分片改用 `client.stream()` 边收边写，不在内存持有整块 `r.content`；DASH 合并走 `run_tool` 带超时，临时 `.m4s` 与未完成 target 在 `finally` 清理。
   - 转录用 `run_tool` 的并发排空与超时，消除 stderr 管道死锁。

**覆盖**：PIP2、PIP3、PIP5（停机部分）、PIP6、PIP7、PIP8、AST4、AST11（mkdir 部分）。

---

### M4 身份、二维码与租约状态机

**现状问题**：账号 `external_id` 是可变字段，重扫时先改后查；QR 会话先 claim 再落库；QR 过期时间两套；已删账号在各处查询里漏过滤；认领是“先查后插”；探测过期逻辑把所有 queued 标错。

**统一设计**

1. `app/core/state.py`：显式状态转移工具
   - `transition(obj, field, to, allowed)`：校验转移表、记录时间；非法转移抛领域异常并映射 409。
   - 用于 QR 会话、探测、租赁、任务、PipelineRun、素材状态、账号状态，统一一种写法。

2. 账号身份 `app/services/account_identity.py`
   - `external_id` 创建后按身份键对待，不原地改。
   - `bind_identity(account_id, platform, external_id, credential)` 单事务：先按 `(platform, external_id)` 查**活跃**账号（排除自身），冲突抛 `IdentityConflict`（409）；再做凭证与状态更新；最后提交。
   - `AccountRepository` 默认过滤 `deleted`，需要时显式 `include_deleted=True`；补账号恢复接口与 UI 入口。
   - 外部身份解析统一 `resolve_external_id(platform, credential)`，check 接口必须回填；抖音手动 Cookie 走同一解析，解析不到且已有活跃账号时拒绝新建。

3. QR 会话 `app/services/qr_sessions.py`
   - 状态：`pending → scanned → confirming → verifying → success | failed | expired`。
   - `deadline_at` 绝对时间存在会话上；浏览器层命中验证码时调用 `extend_deadline`，API 与浏览器共用同一个截止时间。
   - `finish_qr(session_id, status, account_id, message)` 在账号事务**提交之后**调用；并发轮询在 `verifying` 阶段继续返回 pending，绝不提前返回成功但无 account_id。
   - 浏览器会话（Playwright + Xvfb）用 async 上下文管理器统一创建与关闭，所有异常分支都释放。

4. 原子认领（复用并改造 `app/services/claim_lease.py`）
   - `claim(lease_type, entity_id, owner)` 用条件 UPDATE/RETURNING（PG）或事务内 UPDATE（SQLite）一步抢占；不存在时插入并捕获 IntegrityError → `ClaimConflict`（409）。
   - 外部拆解、外部理解、远程 MCP 认领全部走这一个函数。
   - 修改 run 的注册失败也映射为 409，不再 500。

5. 探测生命周期 `app/services/model_probe.py` + `app/api/model_access.py`
   - 探测作为可追踪任务执行，状态机由执行方单点推进。
   - `reconcile_probes` 只把 `created_at < cutoff` 的未终态行标失败/超时，不再碰 queued 和新建行。
   - 模型目录拉取失败记短 TTL 负缓存（与目录缓存同一实现）。

6. 单例订阅与 upsert 查询
   - `_singleton_sub` 统一到 `subscription_service.get_singleton(kind)`：`deleted_at IS NULL` 优先、按 id 排序、多行时收敛。
   - 订阅/作者创建统一走 M6 的 `upsert` / `commit_or_conflict`，不再裸 commit 500。

7. 星算供应商身份（与 M5 一起）
   - 星算供应商主键改为 `(kind="xingsuan", external_account_id)`；provision 只按 identity 匹配，不按 base_url 认领其他供应商；多星算账号各自一行。

**覆盖**：ACC1、ACC4、ACC5、ACC6、ACC7、ACC8（接口层）、ACC9（接口层）、ACC10、ACC11、ACC12、MOD5、MOD6。

---

### M5 平台与模型的外部契约

**现状问题**：平台适配器把非 0 状态码当“没有更多”；模型请求是裸 dict，能力字段靠调用方记得传；外部拆解/理解契约没有统一校验；文档渲染直接 `.get`。

**统一设计**

1. 平台适配器契约 `app/modules/platform_http.py`
   - `PlatformError` 分类：`PlatformAuthError`（Cookie 失效）、`PlatformRateLimitError`、`PlatformApiError`。
   - 各平台适配器提供 `check_envelope(payload)`：抖音判 `status_code == 0`，B 站判 `code == 0`，其他平台同理；由统一 `call_platform(...)` 调用，非 0 一律抛对应异常。
   - 分页只在明确的“没有更多”（`has_more=False` / 空列表 + 有效响应）时停止，错误绝不返回 `[]`。
   - `sync_service` 捕获 `PlatformAuthError` → 账号标记需重登/冷却、`SyncRun=failed` 带原因；`PlatformRateLimitError` → 冷却；不再记成功并推进 `last_sync_at`。
   - 采集、关注列表、订阅同步全部改用该入口。

2. 模型运行时（改造 `app/modules/model_protocols.py` + `app/services/model_access_service.py`，不新建模型网关）
   - `ModelRequest` dataclass：`messages, temperature, max_tokens, timeout, tools, response_format`；`ModelResponse` 类型化。
   - 适配器按协议 `serialize(request, capabilities)`：只写协议支持字段；`supports_temperature=False` 时剥离；`video_request` 的硬编码 `0.2` 删除，由请求对象携带。
   - 所有调用方（理解、拆解、分类、视觉、探测）经 `model_access_service._invoke`（扩展为唯一入口）→ 解析能力 → `serialize` → egress 发送；外部键（`timeout` 等）绝不进请求体。
   - 能力解析单一函数 `effective_capabilities(row)`：
     - `manual_override` 权威：只要协议未变就沿用，不因 provider `config_revision` 或重新探测而失效；UI 标明来源为手动。
     - 否则探测结果新鲜期优先，再回退目录默认。
   - 上游响应解析加类型守卫，失败抛协议异常，探测归类为 unknown 而非崩溃。

3. 外部契约 `app/core/contracts.py`
   - `UnderstandingPayload`、`BreakdownPayload`（沿用并收紧现有 `breakdown_contract`）：Pydantic 校验 + 规范化；非 dict 的结构段归一为已知形状并保留原文；缺省字段用 `None` 而不是伪造 0。
   - 外部回传入库补齐类别、证据等级、置信度、用量、模型、contract_version 等字段；未知字段保留扩展位。
   - 拆解 Markdown 导出与导出的批处理消费类型化模型，不再因坏数据 500。
   - 理解路由 stats 采用“先合并再补 prefilter”，修复覆盖问题。

**覆盖**：MOD3、MOD4、MOD7、MOD8、MOD9、MOD10、MOD11、MOD12、ACC3、ACC7、ACC10、PIP9（结果类型）、FE11（后端显式意图字段）。

---

### M6 数据层不变量与查询

**现状问题**：先查后写遍地点；查询助手各写一份（`rn==1` 漏写）；素材状态字段可被任意接口直接改；嵌入只按 `model_key` 识别；语义索引写时更新、查时不校验；存储索引缓存并发重建；N+1。

**统一设计**

1. `app/core/db_ops.py`（新，基于 SQLAlchemy 方言 `insert().on_conflict_do_update`，PG/SQLite 都支持，无新依赖）
   - `upsert(model, conflict_cols, values, update_cols)`；`commit_or_conflict(db)` 捕获 IntegrityError 回滚并抛 `ConflictError`。
   - FastAPI 全局异常处理：`ConflictError` → 409，`IntegrityError` 兜底 → 409（不再是 500）。
   - 用在：订阅、关注作者、账号身份、向量、告警、认证限流等所有“先查后写”处。

2. DB 约束迁移（alembic，PG 与 SQLite 同一套迁移）
   - 活动 `PipelineRun` 唯一：`(asset_id, kind) WHERE status IN active`（迁移前合并重复 run）。
   - 活动 `SyncRun` 唯一：`(subscription_id) WHERE status IN running`。
   - 星算供应商：`(kind, external_account_id) WHERE kind='xingsuan'`。
   - 活动告警唯一：`(rule, entity_type, entity_id) WHERE resolved_at IS NULL`。
   - `PipelineStep.job_id` 唯一（或非空时唯一索引），防止双 run 撞同一 job。
   - `asset_embedding` 增加 `spec_id`、`dim` 列。

3. 查询层 `app/services/queries.py`（集中现有重复查询）
   - `latest_snapshot_subquery()` 从 `analytics.py` 抽出，`analytics` 报告与 `assets` 批量刷新共用（修复 `rn==1` 漏写）。
   - `load_assets_bundle(ids)` 批量取素材、内容、快照、转写、拆解，供语义重排、导出、拆解导出复用，消除 N+1。
   - 报告查询直接用 join 取最新快照，不再全量 ORM 到 Python 里 setdefault。

4. 素材生命周期 `app/services/asset_service.py`（围绕现有 `asset_state.py`）
   - 状态字段只通过 `mark_pending / mark_done / mark_failed / commit_outputs` 修改。
   - `enqueue_*` 与状态更新在同一事务：先成功登记任务，再写 pending（修复 analyze 409 后永久 pending）。
   - 对账（M2 finalize）覆盖全部状态字段。
   - 导入 `import_service`、采集 `crawl_service`、同步 `sync_service` 共用 `ContentService.ingest()`：处理软删（`deleted_at` 过滤）、冲突 409、下游任务登记（分析/嵌入）。

5. 嵌入规格（`app/services/semantic_search.py` + 迁移）
   - `EmbeddingSpec = (provider_id, model_key, dimensions)`，活跃规格记在设置里；`asset_embedding.spec_id` 指向规格。
   - 查询只取当前活跃规格且维度匹配的行；余弦维度不一致显式视为未索引，不返回 0.0。
   - 索引跳过条件 = 同 spec + 同 content_hash + 同 dim；切换模型后旧规格自然失效，后台/界面提示重建。
   - 查询时比对当前 content_hash，过期行不入结果并排队重建（修复“文档承诺但未实现”）。
   - 文章导入、标题更新等所有内容变更走 `ContentService` 的 after-change 钩子登记嵌入，不再依赖转录成功这一处。

6. 存储 `app/core/storage.py` + `app/services/storage_lifecycle.py`
   - `StoragePaths` 单一来源（data root / cache root / workspace root）。
   - 文件索引单飞刷新（asyncio 锁 + 世代号），并发请求共享一次遍历；`_cover_cache_dir` 进程内只建一次。
   - 孤儿扫描基于文件索引缓存，不每次全树 rglob；删除素材时按 `asset_id` 字段解队列任务（支持各种 payload 形状）。

7. 告警：见 M2 第 7 条，数据库唯一键由 `db_ops` upsert。

**覆盖**：AST1、AST3、AST5、AST6、AST9、AST10、AST11、AST12、ACC8、ACC9、ACC12、PIP11（数据库部分）。

---

### M7 前端运行时

**现状问题**：每页手写 loading / 轮询 / 复制 / 分页 / 事件监听；全局拦截器对静默轮询也弹错；keep-alive 页面收不到失效事件；后端已有接口未接线；生产路由和 HTML 注入有残留。

**设计取向（product register）**：这是管理后台/工具型界面，沿用现有 Element Plus 组件、布局和文案风格；**不做视觉改版、不引入新设计语言**。当前仓库没有 PRODUCT.md / DESIGN.md，本方案不新建设计令牌，只按现有体系补齐交互状态（busy/loading/error/empty）的一致性。所有修复只改行为与接线。

1. `web/src/api.ts`
   - `apiCall(op, { silent, timeout, signal })`：`silent` 时拦截器不弹全局错误 toast；axios 实例设默认超时（轮询与长任务可单独传）；把错误规范成统一结构。
   - 新增带请求取消（AbortController）支持。

2. `web/src/composables/`（用 bun 自带 `bun test` 覆盖，不引新测试框架）
   - `useAction(fn)`：`{ run, loading }` 单飞守卫，run 未完成时忽略重复调用；用于登录、创建 Key、星算登录、检测模型等所有提交按钮。
   - `usePolling(fn, { interval, silent, immediate, pauseWhenHidden, backoff })`：卸载/失活自动停止、不重叠、默认静默（不置 loading、不弹错）；用于 Pipeline、Crawl、FollowedCreators、QR 轮询。
   - `useClipboard()`：async 复制 + 失败降级 + 仅在成功后提示；所有复制按钮统一使用。
   - `usePagedList(fetcher)`：服务端分页/筛选/排序/总数与 `PagedBar` 对接；AI 调用日志、采集内容列表用它。
   - `useLiveInvalidation(types, reload)`：订阅 `xsai:events-changed`，按资源类型过滤；keep-alive 页面在 `onActivated` 订阅、`onDeactivated` 退订；`Layout.vue` 把 `lastEventId` 存 localStorage。

3. SSE 协议（`app/core/events.py` + `app/main.py` + Layout）
   - 客户端首连带 `Last-Event-ID`（或 `after` 参数）；无游标的新连接从当前最大 id 开始，不再回放全部历史。
   - 事件携带 `{id, type, resource, resource_id}`；`publish` 唤醒进程内订阅队列，跨进程仍走数据库轮询但按自适应间隔。
   - 前端统一在 Layout 分发，各页只声明关心的资源类型。Pipeline 的 4 个接口不再被每个事件触发一遍。

4. 接线与交互修复
   - 表单统一只保留 `@submit.prevent` 一条提交路径，删除输入框上的 `@keyup.enter` 重复提交；所有按钮绑定 `:loading`/`:disabled`。
   - 模型接入「检测模型」：切到模型清单并对未验证槽位发起探测，不再打开接入弹窗。
   - 关键词采集：运行记录抽屉接入已有 `listCrawledContents`，任务卡接入 `search`，展示 `to_candidate=false` 的内容。
   - AI 调用日志：筛选/Key/分页全部下推后端（已有 offset/limit），总数用后端值；兼容旧接口时文案改“最近 N 条”。
   - 模型分配保存：后端分配接口接收显式 `left_empty` 意图（M5），不再把“未选模型”误记成留空；前端在未留空且未选模型时阻止保存。
   - 模型接入：星算验证码回车走 `useAction` 单飞；复制 Key、复制 MCP 命令统一 `useClipboard`。
   - 处理队列：轮询走 `usePolling({silent:true})`，loading 只用于首次与手动刷新。
   - 保留/清理：`design-preview` 路由仅 DEV 注册；移除 `dangerouslyUseHTMLString`（改用文本弹窗或 `SafeHtml`）；Cookie 表单 label 用真实字段名；采集运行状态用共享中文映射模块（与 FollowedCreators 合并）。
   - `onMounted` 初始化请求补错误处理。

**覆盖**：FE1 至 FE15 全部；PIP10 前端部分。

---

### M8 运维单一实现

**现状问题**：升级/备份/恢复/健康检查/服务控制在 bash 与 updater 引擎各写一套且顺序互相矛盾（先 pin 后验、先停后校验、回滚不回写版本、trap 删数据、热拷贝 WAL、缺 profile、缺 macOS 哈希）。

**统一设计**

1. `app/ops/`：纯标准库包，系统 `python3` 可直接运行，也可被 updater 边车 import（同一份实现，脚本只做参数转发）
   - `envfile.py`：`.env` 解析与写入，按 shell 规则转义/加引号，原子写 + `chmod 600`。
   - `health.py`：`check(base_url, expected_version)` 断言 HTTP 200 + JSON `app_version == expected` + `db_in_sync is True`；边车现有 `health_is_target` 复用它。
   - `services.py`：服务控制抽象，自动识别 systemd --user / launchd / pidfile / Docker Compose，提供 `stop/start/status/wait_healthy`；`install-local.sh`、`upgrade.sh`、`restore-local.sh`、卸载脚本共用。
   - `archive.py`：安全 tar 解包（复用边车 `_unsafe_archive_member` 的成员校验，拒绝绝对路径、`..`、链接逃逸）、sha256 用 `hashlib`（跨 macOS）、manifest（版本、校验和、成员清单）。
   - `backup.py` / `restore.py`：一致性快照。SQLite 用 `sqlite3.Connection.backup()` 在线备份，不直接拷 WAL 文件；Postgres 用 pg_dump（或通过容器执行）。恢复先解到 staging 并校验，再原子切换；SQLite 恢复不带旧 `-wal/-shm`；旧目录在成功后才删除，失败时回退，trap 不删唯一副本。
   - `release.py`：发布状态机，Docker 与 local 共用同一顺序：
     1. `prepare`：准备目标版本（拉镜像 / 构建到新的 release 目录），不改当前生效指针
     2. `backup`：一致快照 + 校验通过
     3. `stop`：停旧服务
     4. `deploy + migrate`：切到目标版本并迁移
     5. `start + verify`：健康检查（版本 + `db_in_sync`）
     6. `commit`：**验证通过后**才写 `.env` 的 `PLATFORM_VERSION` 或切换 local 的 `current` 指针
     7. 任一步失败：`rollback` 恢复旧版本指针/镜像与备份，拉起旧服务并验证
   - local 发布采用 `releases/<version>/` + `current` 符号链接：新版本构建并验证后再原子切换，旧 release 留作回滚；这解决“就地 git checkout 失败后服务停着”和“旧进程边跑边迁移”。
   - 边车 `app/updater/service.py` 的备份校验提前到停服前，回滚始终执行恢复旧服务；与 `release.py` 共享 `archive/backup/restore/health` 函数。
   - `scripts/*.sh` 保留现有 CLI 参数与输出约定，内部调用 `python3 scripts/ops.py <cmd>`；删除 bash 里重复的 pin/健康检查/tar/哈希逻辑。

2. 配置与部署
   - `.env.example` 的 `PLATFORM_SERVE_FRONTEND` 改为 `true`；增加契约测试解析 compose 配置确认为 true。
   - 所有解析 updater 镜像的 compose 调用统一带 `--profile updater`（单点 helper）。
   - 新增只读 `doctor` 检查：serve_frontend 与部署模式是否一致、版本 pin 与运行版本是否一致、备份目录权限、存储/后端权限等。
   - systemd 环境变量加引号并转义 `%`。

**覆盖**：OPS1 至 OPS12 全部。

---

## 四、发现到机制映射

> **关闭状态（2026-12-16 本地验收 + 发布 v1.0.39 + fnOS NAS 真机验收通过）**：80 条唯一发现（`SEC1≡MOD1`、`SEC2≡MOD2`，表中 82 行为去重前映射）已逐条落地根因机制并补齐回归证据；证据列给出对应自动化测试。架构护栏 `tests/architecture` + `tests/test_egress_boundary.py` 共 `25 passed`，`baselines.py` 白名单全部为空。已发布 `v1.0.39`（CI run `49697115539` success），NAS 升级后 `/api/system/version` 为 `v1.0.39` / commit `398d862f5e6e0c42bc24f1c30b5001ef22230bdc` / `db_revision=0044` / `db_in_sync=true`；真机只读验收 `acceptance_release_nas.py` 41/41、`acceptance_call_log_readability.py` 18/18（只读模式 5 项 SKIP）、`acceptance_semantic_search_nas.py` 29/29，证据见 `docs/plans/evidence/2026-12-16-release-v1.0.39/`。生产 NAS 未执行故障回滚演练（避免影响线上数据，回滚路径由自动化测试覆盖）。


### 安全（M1）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| SEC1 / MOD1 | P1 | operate 越权取密钥、改 base_url | M1 策略 + 凭据绑定 | 1 | `tests/test_model_access_api.py::test_operate_cannot_change_provider_connection`、`test_preview_models_stored_key_cannot_be_sent_to_another_base_url`、`test_provider_import_address_change_needs_new_key_and_verification`；`tests/architecture/test_route_authz_coverage.py` |
| SEC2 / MOD2 | P1 | provider base_url SSRF、错误回显 | M1 egress 统一出站 | 1 | `tests/test_egress_ssrf.py::test_private_and_metadata_urls_are_rejected`、`test_hostname_resolving_to_private_address_is_rejected`、`test_redirect_hops_are_checked_and_redirect_loop_is_bounded`；`tests/test_model_protocols.py::test_upstream_error_message_does_not_echo_plain_text_body` |
| SEC3 | P2 | CGNAT 100.64/10 漏判 | M1 is_global | 1 | `tests/test_egress_request.py::test_non_global_addresses_are_not_public` |
| SEC4 | P3 | MCP 只认 read/operate/admin | M1 策略下沉到工具背后接口 | 1 | `tests/test_mcp_remote.py::test_scope_less_key_cannot_reach_tool`、`test_scope_less_key_is_the_only_scope_rejected_here`；`tests/architecture/test_route_authz_coverage.py` |
| SEC5 | P3 | MCP 端口来自 Host 头 | M1 internal 调用走配置端口 | 1 | `tests/test_mcp_remote.py::test_scope_port_uses_asgi_server_not_host_header`、`test_remote_base_points_at_self_not_default_port` |
| SEC6 | P3 | 文章图片硬编码 HMAC | M1 并入 media_signature | 1 | `tests/test_media_signature.py::test_article_image_signature_verifies_and_is_bound_to_asset_and_index`、`test_article_image_signature_expires_and_rejects_tampering`、`test_article_image_key_is_domain_separated_from_media_url_key` |
| SEC7 | P3 | 登录全局预算 DoS | M1 失败计数 + 成功清空 | 1 | `tests/test_auth_hardening.py::test_successful_login_clears_ip_and_global_failure_buckets`、`test_global_failure_saturation_does_not_lock_out_correct_password`、`test_client_ip_honors_forwarded_headers_only_from_trusted_proxy` |

### 账号（M4 / M5 / M6）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| ACC1 | P1 | 重扫提前改 external_id，冲突 500 | M4 bind_identity 单事务 | 3 | `tests/test_phase3_m4_exit.py::test_credential_update_identity_conflict_is_409_and_keeps_original`、`test_check_identity_conflict_reverts_credential_and_identity`；`tests/test_account_identity_phase1.py::test_qr_without_identity_never_reuses_existing_account` |
| ACC2 | P1 | 同步 dedup_key 含 force，并发双跑 | M2 JobSpec dedup_fields | 2 | `tests/test_job_specs.py::test_sync_dedup_identity_ignores_force_and_field_order`；`tests/test_phase5_m6_exit.py::test_sync_run_only_one_running_per_subscription` |
| ACC3 | P1 | 平台非 0 状态码被吞 | M5 platform_http 异常 | 3 | `tests/test_phase3_m4_exit.py::test_bilibili_nonzero_envelope_code_is_not_swallowed`、`test_douyin_nonzero_status_code_maps_to_platform_error` |
| ACC4 | P2 | QR claim 早于落库与验活 | M4 QR 状态机 + finish_qr | 3 | `tests/test_phase3_m4_exit.py::test_qr_session_begin_verify_single_winner_and_replay`、`test_qr_poll_while_verifying_returns_pending_not_success`、`test_qr_terminal_error_replay_keeps_account_id` |
| ACC5 | P2 | QR 300s 不认验证码延长 | M4 deadline_at 共用一个时间 | 3 | `tests/test_phase3_m4_exit.py::test_qr_captcha_extends_shared_deadline` |
| ACC6 | P2 | deleted 未过滤、无恢复入口 | M4 AccountRepository + 恢复接口 | 3 | `tests/test_phase3_m4_exit.py::test_deleted_identity_blocks_create_with_restore_hint_then_restore_works`；`tests/test_followed_creators_api.py::test_restore_brings_creator_back_and_reactivates_sources` |
| ACC7 | P2 | 抖音手动 Cookie external_id 空 | M5 resolve_external_id 契约 | 3 | `tests/test_account_identity_phase1.py::test_manual_create_without_id_resolves_douyin_identity_and_dedupes` |
| ACC8 | P2 | 订阅重复/归档 500 | M6 upsert + 冲突 409 | 3 | `tests/test_phase3_m4_exit.py::test_duplicate_subscription_returns_409_and_archived_hints_restore`、`test_subscription_create_race_maps_integrity_error_to_409` |
| ACC9 | P2 | 关注列表刷新唯一键 500 | M4 回写 existing + M6 upsert | 3 | `tests/test_followed_creators_api.py::test_refresh_duplicate_author_in_same_page_creates_one_subscription` |
| ACC10 | P2 | 星算按 base_url 认领供应商 | M4/M5 供应商身份 external_account_id | 3 | `tests/test_xingsuan_login.py::test_provider_claim_uses_xingsuan_identity_not_shared_base_url`、`test_provider_claim_backfills_single_legacy_xingsuan_row` |
| ACC11 | P3 | browser_qr 资源泄漏 | M4 会话上下文管理器 | 3 | `tests/test_browser_qr.py::test_close_releases_context_playwright_and_temp_profile`、`test_temp_profile_is_not_created_when_shared_works` |
| ACC12 | P3 | _singleton_sub 无排序/过滤 | M4 subscription_service 规范查询 | 3 | `tests/test_phase3_m4_exit.py::test_get_singleton_prefers_active_and_converges_duplicates`、`test_get_or_create_singleton_reuses_row_after_integrity_error` |

### 素材与检索（M6 / M2 / M3）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| AST1 | P1 | 嵌入维度不一致静默 0 分 | M6 EmbeddingSpec + dim 过滤 | 5 | `tests/test_phase5_m6_exit.py::test_dimension_change_marks_needs_rebuild_and_search_correct_after_rebuild` |
| AST2 | P2 | analyze 409 后 pending 永久卡住 | M2/M6 先登记后置状态 | 2 | `tests/test_phase5_m6_exit.py::test_analyze_enqueue_409_leaves_no_pending_residue`、`test_import_registers_downstream_analyze_and_embedding` |
| AST3 | P2 | 批量刷新漏 rn==1 | M6 共享 latest_snapshot_subquery | 5 | `tests/test_phase5_m6_exit.py::test_latest_snapshots_uses_rn1_by_captured_at_then_id` |
| AST4 | P2 | _inline/_cover 残留 | M3 JobWorkspace / 缓存目录 | 2 | `tests/test_workspace.py::test_job_workspace_context_manager_cleans_on_exception`、`test_job_workspace_async_context_manager`、`test_storage_paths_use_configured_workspace_dir`；`tests/test_phase5_m6_exit.py::test_cover_cache_directory_is_created_once` |
| AST5 | P2 | 语义索引不保鲜、导入/改标题不重建 | M6 ContentService 变更钩子 + 查询校验 | 5 | `tests/test_phase5_m6_exit.py::test_search_excludes_stale_hash_and_queues_reindex`、`test_import_registers_downstream_analyze_and_embedding` |
| AST6 | P2 | 对标报告全量快照 ORM | M6 查询层 join 最新快照 | 5 | `tests/test_breakdown_api.py::test_creator_report_query_count_does_not_grow_with_rows`、`test_creator_report_shape_and_math` |
| AST7 | P2 | 告警按 job.id 去重不消解 | M2 业务键 outcome + M6 唯一键 | 2 | `tests/test_alerts.py::test_failures_of_same_asset_merge_across_job_types`、`test_resolved_business_alert_reopens_on_new_failure`；`tests/test_job_specs.py::test_business_entity_mapping_and_alert_key` |
| AST8 | P3 | 下载 payload 不同导致去重失效 | M2 JobSpec dedup_fields | 2 | `tests/test_job_specs.py::test_download_dedup_identity_is_only_asset_id`、`test_validate_job_payload_requires_business_key` |
| AST9 | P3 | 导入不看 deleted_at、并发 500 | M6 ContentService.ingest + upsert | 5 | `tests/test_phase5_m6_exit.py::test_concurrent_import_race_returns_200_and_no_duplicate_content`、`test_import_does_not_reuse_soft_deleted_asset` |
| AST10 | P3 | 语义/导出 N+1 | M6 load_assets_bundle | 5 | `tests/test_phase5_m6_exit.py::test_load_assets_bundle_is_bounded_by_constant_sql`、`test_semantic_search_with_rerank_query_count_does_not_grow_with_rows`、`test_breakdown_export_query_count_does_not_grow_with_rows` |
| AST11 | P3 | 索引雷群、孤儿全树扫、每行 mkdir | M6 单飞刷新 + StoragePaths | 5 | `tests/test_phase5_m6_exit.py::test_cached_root_file_sizes_cold_load_is_single_flight`、`test_cached_dir_size_expired_refresh_is_single_flight`、`test_cover_cache_directory_is_created_once`、`test_orphan_scan_reuses_cached_file_index` |
| AST12 | P3 | 向量/告警 upsert 竞态 | M6 db_ops.upsert | 5 | `tests/test_phase5_m6_exit.py::test_vector_upsert_is_idempotent_and_spec_scoped`；`tests/test_alerts.py::test_failure_alert_dedupes_same_job`；`tests/test_phase3_m4_exit.py::test_get_or_create_singleton_reuses_row_after_integrity_error` |

### 模型接入（M5 / M1 / M4）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| MOD1 / SEC1 | P1 | operate 取密钥 | M1 | 1 | 同 SEC1：`tests/test_model_access_api.py::test_operate_cannot_change_provider_connection`、`test_preview_models_stored_key_cannot_be_sent_to_another_base_url`、`test_provider_import_address_change_needs_new_key_and_verification`；`tests/architecture/test_route_authz_coverage.py` |
| MOD2 / SEC2 | P1 | base_url SSRF | M1 | 1 | 同 SEC2：`tests/test_egress_ssrf.py::test_private_and_metadata_urls_are_rejected`、`test_hostname_resolving_to_private_address_is_rejected`；`tests/test_model_protocols.py::test_upstream_error_message_does_not_echo_plain_text_body` |
| MOD3 | P1 | temperature 能力未传运行调用 | M5 类型化 ModelRequest + serialize | 4 | `tests/test_phase4_m5_exit.py::test_anthropic_claude_chat_request_body_snapshot_has_no_temperature_or_private_keys`、`test_gemini_video_request_body_snapshot_has_no_temperature`、`test_temperature_is_kept_for_models_that_support_it` |
| MOD4 | P2 | manual_override 被 revision 打成 stale | M5 能力解析单函数 | 4 | `tests/test_phase4_m5_exit.py::test_manual_override_survives_revision_and_probe_upgrade_but_stales_on_protocol_change`；`tests/test_model_catalog.py::test_catalog_write_does_not_override_probe_or_manual` |
| MOD5 | P2 | reconcile_probes 误杀 queued | M4 探测状态机 | 4 | `tests/test_provider_binding.py::test_reconcile_probes_leaves_fresh_queued_job_alone` |
| MOD6 | P2 | 认领无锁 500/双赢 | M4 原子 claim | 3 | `tests/test_phase3_m4_exit.py::test_claim_race_loser_gets_conflict_not_integrity_error`、`test_claim_race_same_agent_renews_same_token`、`test_breakdown_claim_db_race_returns_conflict` |
| MOD7 | P2 | 拆解坏数据导出 500 | M5 contracts 归一 | 4 | `tests/test_phase4_m5_exit.py::test_bad_sections_breakdown_endpoint_and_export_do_not_500`、`test_render_breakdown_handles_wrong_top_level_types`、`test_export_md_and_json_tolerate_non_list_tags` |
| MOD8 | P2 | 外部理解缺字段、置信度 0 | M5 contracts 补齐 | 4 | `tests/test_phase4_m5_exit.py::test_external_understanding_report_fills_all_fields`、`test_external_understanding_without_confidence_stores_none_and_prompt_does_not_inject_zero` |
| MOD9 | P3 | prefilter 统计被覆盖 | M5 先合并再补 | 4 | `tests/test_phase4_m5_exit.py::test_run_understand_keeps_prefilter_stats_after_merging_routed` |
| MOD10 | P3 | 非标准响应崩溃 | M5 适配器类型守卫 | 4 | `tests/test_phase4_m5_exit.py::test_malformed_upstream_response_raises_protocol_error`、`test_malformed_response_details_are_actionable`、`test_probe_parse_json_text_rejects_non_object_with_protocol_error` |
| MOD11 | P3 | 目录失败无负缓存 | M4/M5 短 TTL 缓存 | 4 | `tests/test_model_catalog.py::test_load_catalog_failure_is_negatively_cached` |
| MOD12 | P3 | timeout 字段透传上游 | M5 ModelRequest 白名单 | 4 | `tests/test_phase4_m5_exit.py::test_anthropic_claude_chat_request_body_snapshot_has_no_temperature_or_private_keys`、`test_gemini_video_request_body_snapshot_has_no_temperature` |

### 队列与工作流（M2 / M3）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| PIP1 | P1 | 判死不关工作流步骤 | M2 唯一 finalize_job | 2 | `tests/test_queue_stale_budget.py::test_reclaim_exhausted_closes_workflow_step_and_run` |
| PIP2 | P1 | 事件循环同步 ffmpeg | M3 run_tool 异步 + 超时 | 2 | `tests/test_proc.py::test_run_tool_captures_output`、`test_run_tool_timeout_kills_process_and_returns_timed_out`；`tests/architecture/test_no_blocking_subprocess.py` |
| PIP3 | P1 | 文件名二次截断覆盖 | M3 media_naming 唯一预算 | 2 | `tests/test_media_naming.py::test_long_title_keeps_part_and_cid_within_budget`、`test_multipart_pages_with_same_long_title_do_not_collide`、`test_different_cids_do_not_collide_even_with_identical_long_title` |
| PIP4 | P1 | 外部拆解步骤误 DONE | M2 声明式外部闸门 | 2 | `tests/test_workflow_engine.py::test_external_breakdown_parks_step_without_a_job`；`tests/test_workflow_identity.py::test_late_job_completion_does_not_overwrite_parked_external_step`、`test_external_breakdown_handler_and_finalize_leave_step_parked` |
| PIP5 | P2 | 停机立即 cancel、重启卡 30 分钟 | M2/M3 协作取消 + 启动回收 | 2 | `tests/test_queue_stale_budget.py::test_startup_reclaim_all_takes_fresh_running_job`、`test_worker_cancellation_requeues_job_and_refunds_attempt` |
| PIP6 | P2 | DASH ffmpeg 无超时、清理泄漏 | M3 run_tool + finally | 2 | `tests/test_bilibili_download.py::test_download_dash_merge_timeout_cleans_all_temp_files`、`test_fetch_to_file_removes_partial_target_on_cancelled`；`tests/test_proc.py::test_run_tool_timeout_kills_process_and_returns_timed_out` |
| PIP7 | P2 | Range 分片整块进内存 | M3 流式写盘 | 2 | `tests/test_bilibili_download.py::test_probe_size_streams_range_without_reading_body`、`test_fetch_parallel_streams_chunks_into_offsets`、`test_fetch_serial_ok_when_complete` |
| PIP8 | P2 | 转录 stderr 死锁 | M3 并发排空 + 超时 | 2 | `tests/test_proc.py::test_run_tool_does_not_deadlock_on_large_stderr` |
| PIP9 | P2 | 多P 忽略单页失败 | M2/M5 类型化结果汇总 | 2 | `tests/test_bili_multi_page.py::test_download_multi_pages_reports_partial_failure`、`test_download_multi_pages_writes_each` |
| PIP10 | P2 | SSE 全量回放、每秒查库 | M2 事件元数据 + M7 游标/唤醒 | 2/6 | `tests/test_event_outbox.py::test_events_since_supports_reconnect_cursor`、`test_subscribe_replays_committed_events`、`test_fresh_subscribe_starts_at_current_max_and_formats_envelope`、`test_publish_wakes_in_process_subscriber_immediately`；`web/src/composables/composables.test.ts::useLiveInvalidation filters resources, debounces bursts and unsubscribes` |
| PIP11 | P2 | 并发注册双 run、步骤撞 job | M2 幂等注册 + M6 唯一索引 | 2 | `tests/test_phase5_m6_exit.py::test_pipeline_step_job_id_is_unique_when_not_null`、`test_sync_run_only_one_running_per_subscription`；`tests/test_workflow_identity.py::test_unique_index_blocks_second_active_run`、`test_get_or_create_run_recovers_from_concurrent_insert` |
| PIP12 | P2 | 重新下载失败清空文件字段 | M2 commit_asset_outputs 仅成功更新 | 2 | `tests/test_download_handler.py::test_redownload_failure_preserves_existing_video_file`、`test_commit_asset_outputs_whitelists_fields`、`test_finalize_job_failure_does_not_commit_outputs` |

### 前端（M7）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| FE1 | P1 | 登录/设置回车双提交 | M7 useAction + 单一 submit | 6 | `tests/architecture/test_frontend_static_rules.py::test_no_duplicate_submit_via_keyup_enter`；`web/src/composables/composables.test.ts::useAction single-flights duplicate submissions` |
| FE2 | P2 | 检测模型打开供应商弹窗 | M7 切模型 tab + probe | 6 | `tests/architecture/test_frontend_static_rules.py::test_model_verify_action_switches_to_models_tab_and_probes` |
| FE3 | P2 | 仅入库内容不可见、REST 未接线 | M7 listCrawledContents + search | 6 | `tests/architecture/test_frontend_static_rules.py::test_crawl_contents_and_semantic_search_are_wired`；`tests/test_keyword_search.py::test_contents_endpoint_returns_asset_less_items`、`test_search_endpoint_returns_items` |
| FE4 | P2 | 复制 Key 假成功 | M7 useClipboard | 6 | `web/src/composables/composables.test.ts::useClipboard only reports success after a copy path succeeds`；`tests/architecture/test_frontend_static_rules.py::test_no_direct_navigator_clipboard` |
| FE5 | P2 | 双击创建两把 Key | M7 useAction | 6 | `web/src/composables/composables.test.ts::useAction single-flights duplicate submissions`（AiAccess 创建 Key 已改用 useAction） |
| FE6 | P2 | 星算验证码回车双登录 | M7 useAction | 6 | `web/src/composables/composables.test.ts::useAction single-flights duplicate submissions`（Login / 星算验证码共用 useAction） |
| FE7 | P2 | 轮询 loading 闪烁、toast 风暴 | M7 usePolling(silent) + apiCall | 6 | `web/src/composables/composables.test.ts::usePolling keeps silent errors quiet and records lastError`、`usePolling reports errors when not silent`、`usePolling never overlaps and stops cleanly` |
| FE8 | P2 | 调用日志只 100 条无分页 | M7 usePagedList 服务端下推 | 6 | `web/src/composables/composables.test.ts::usePagedList drives server pagination, filters and totals`；`tests/test_ai_call_logs.py::test_call_logs_filters_and_total_header` |
| FE9 | P3 | SSE 只 Pipeline 监听 | M7 useLiveInvalidation | 6 | `web/src/composables/composables.test.ts::useLiveInvalidation filters resources, debounces bursts and unsubscribes`；`tests/test_event_outbox.py::test_publish_wakes_in_process_subscriber_immediately` |
| FE10 | P3 | 长轮询不随卸载取消 | M7 usePolling + AbortController | 6 | `web/src/composables/composables.test.ts::usePolling aborts the in-flight signal on stop`、`usePolling never overlaps and stops cleanly` |
| FE11 | P3 | 指定模型未选却保存成留空 | M5 显式 left_empty + M7 阻止保存 | 4/6 | `tests/test_model_access_api.py::test_every_slot_can_be_left_empty`、`test_left_empty_video_slot_is_a_choice_not_a_defect`；`tests/architecture/test_frontend_static_rules.py::test_model_assignment_saves_explicit_left_empty_choice` |
| FE12 | P3 | design-preview 生产可访问 | M7 DEV 条件注册 | 6 | `tests/architecture/test_frontend_static_rules.py::test_design_preview_not_registered_in_production_router` |
| FE13 | P3 | dangerouslyUseHTMLString | M7 文本/SafeHtml | 6 | `tests/architecture/test_frontend_static_rules.py::test_no_dangerously_use_html_string` |
| FE14 | P3 | Cookie 字段全标“凭证” | M7 真实字段名 | 6 | `tests/architecture/test_frontend_static_rules.py::test_accounts_form_uses_platform_credential_field_labels`；`tests/test_accounts_api.py::test_platforms_listing_exposes_real_credential_field_labels` |
| FE15 | P3 | 采集状态英文枚举 | M7 共享中文映射 | 6 | `web/src/utils/runStatus.test.ts`；`tests/architecture/test_frontend_static_rules.py::test_pages_use_shared_run_status_labels` |

### 运维（M8）

| 编号 | 级别 | 发现 | 机制 | 阶段 | 关闭证据 |
|---|---|---|---|---|---|
| OPS1 | P1 | 先 pin 后健康检查 | M8 release 状态机（验证后 commit） | 7 | `tests/test_ops_release_phase7.py::test_upgrade_docker_success_pins_version_only_after_health`、`test_upgrade_docker_health_failure_restores_old_volume_and_never_pins`、`test_upgrade_local_success_orders_steps_and_switches_current` |
| OPS2 | P1 | local_stop 停不掉 systemd/launchd | M8 services 抽象 | 7 | `tests/test_ops_phase7.py::test_service_kind_detection_systemd_launchd_pid`、`test_service_systemd_stop_and_start_use_both_units`、`test_service_pidfile_stop_only_kills_our_process_and_clears_pidfile` |
| OPS3 | P1 | .env.example 关前端 | M8 配置修复 + 契约测试 | 7 | `tests/test_ops_phase7.py::test_ops_phase7_environment_example_serves_frontend`；`tests/test_deployment_contract.py` |
| OPS4 | P1 | WAL 热拷贝 SQLite | M8 backup 在线快照 | 7 | `tests/test_ops_phase7.py::test_backup_sqlite_snapshot_reads_live_wal_without_copying_wal`、`test_backup_local_packages_online_snapshot_and_data_files` |
| OPS5 | P1 | local 停服后失败无人重启 | M8 staging release + 失败回滚 | 7 | `tests/test_ops_release_phase7.py::test_upgrade_local_migration_failure_restores_backup_before_starting_new`、`test_upgrade_local_configure_failure_restarts_old_service`、`test_upgrade_local_restore_failure_falls_back_to_restarting_old_service`、`test_upgrade_local_backup_or_checksum_failure_never_stops_old_service` |
| OPS6 | P2 | 边车回滚先停后校验 | M8 校验前置 + 回滚必执行 | 7 | `tests/test_ops_updater_phase7.py::test_engine_backup_validation_failure_brings_old_services_back_without_restore`、`test_engine_backup_validation_failure_and_rollback_failure_is_reported` |
| OPS7 | P2 | restore-local trap 删原数据 | M8 staging 切换 + trap 不删旧 | 7 | `tests/test_ops_phase7.py::test_restore_local_failure_after_swap_rolls_back_original_data`、`test_restore_local_validation_failure_does_not_stop_service`、`test_restore_local_stages_sqlite_and_strips_stale_wal_and_pid`；`tests/test_deployment_contract.py::test_local_restore_validates_before_stopping_and_restores_sqlite_stage` |
| OPS8 | P2 | 健康检查只看 200 | M8 health.check 版本+db_in_sync | 7 | `tests/test_ops_phase7.py::test_health_is_target_requires_exact_version_synced_db_and_valid_commit`、`test_health_check_and_wait_healthy_retry_until_target` |
| OPS9 | P2 | compose 缺 --profile updater | M8 单点 compose helper | 7 | `tests/test_ops_phase7.py::test_compose_resolve_updater_image_forces_profile_and_version_override` |
| OPS10 | P2 | .env.local-install 注入/权限 | M8 envfile 写入器 | 7 | `tests/test_ops_phase7.py::test_envfile_parse_shell_quoting_and_comments`、`test_envfile_format_value_quotes_unsafe_values_and_round_trips`、`test_envfile_write_new_file_mode_600_and_preserves_existing_mode`、`test_envfile_atomic_write_falls_back_to_in_place_on_ebusy` |
| OPS11 | P2 | restore tar 路径穿越 | M8 archive 安全解包 | 7 | `tests/test_ops_phase7.py::test_archive_unsafe_member_detection`、`test_archive_safe_extract_rejects_traversal_before_writing`、`test_archive_safe_extract_preserves_safe_symlink_and_rejects_escaping` |
| OPS12 | P2 | macOS 无 sha256sum | M8 hashlib 校验 | 7 | `tests/test_ops_phase7.py::test_archive_checksum_required_and_tamper_detection`、`test_archive_create_package_writes_manifest_and_sha256` |
---

## 五、分阶段路线

每个阶段独立可合并、测试全绿；阶段内先删旧路径再接新路径，避免双轨长期存在。

### Phase 0：公共底座与护栏（不改业务行为，除 IntegrityError 409）
- `app/core/db_ops.py`（upsert、commit_or_conflict）+ 全局异常映射。
- `app/core/state.py`（转移校验工具）。
- `app/core/authz.py` 空壳与策略表骨架。
- 架构护栏测试框架（AST 扫描 + 路由策略覆盖检查 + 前端静态规则）。
- 同步 `docs/known-issues.md` 与本方案编号。
- 退出：现有 1869 测试全绿；新护栏测试先以白名单标注现状，后续阶段逐个清零。

### Phase 1：安全边界（M1）
- 策略表全量落地并替换路由里的散落判断；operate 无法访问 provider 凭证端点。
- 凭据与 base_url 绑定；preview/import 新语义。
- egress 扩展：is_global、pinned IP、重定向、错误脱敏、build_url；LLM/平台/图片迁移。
- 文章图片签名并入 media_signature；MCP 端口/scope；登录预算。
- 退出：SSRF 与越权回归测试、架构测试“除 egress 外无 httpx 客户端”通过。

### Phase 2：执行底座与任务生命周期（M2 + M3）
- JobSpec 注册表与显式 dedup；`finalize_job` 单出口；janitor/runner/启动回收共用。
- 工作流外部闸门声明化；活动 run 唯一索引迁移；步骤定位改 (run_id, step)。
- handler 结果类型化与 `commit_asset_outputs`；多P 汇总；告警业务键（M6 upsert 先引入 db_ops 部分）。
- `proc.run_tool`、`JobWorkspace`、`media_naming`；媒体下载/转录/理解/视频信号迁移；Range 流式；DASH 超时；清理临时文件。
- 退出：模拟 stale running 能关闭步骤；外部拆解停 parked；长标题/多P 命名不覆盖；ffmpeg 超时/取消不挂；文件名与临时文件测试。

### Phase 3：身份、二维码、租约、平台契约（M4 + M5 平台部分）
- AccountRepository 默认过滤 deleted、恢复入口；bind_identity；QR 状态机 + 共用 deadline + finish_qr；browser 会话上下文管理。
- 原子 claim；探测状态机（仅过期超时行）；订阅/单例/关注刷新走 upsert。
- platform_http 异常体系接入抖音/B站/采集/关注/同步；账号失效与冷却联动。
- 星算供应商身份键与 provision 改造；移除 base_url 认领。
- 退出：并发重扫/并发 claim/并发订阅测试；平台非 0 状态码测试；QR 并发轮询测试。

### Phase 4：模型运行时与外部契约（M5 其余）
- ModelRequest/Response 类型化，适配器按 capabilities 序列化；所有调用方经唯一入口；manual_override 语义；探测与目录缓存。
- Understanding/Breakdown 契约归一、外部回传补字段、Markdown 导出安全、路由 stats 合并。
- 模型分配 `left_empty` 显式字段（前端在 Phase 6 对接）。
- 退出：claude/gemini 类模型不带 temperature 的请求体快照测试；坏数据导出不 500；外部回传字段完整。

### Phase 5：数据层（M6）
- EmbeddingSpec 迁移与查询/索引逻辑；重新嵌入路径。
- 共享查询层（latest snapshot、bundle loader）；导出/报告改写。
- ContentService.ingest 统一导入/采集/同步入口与下游登记；素材生命周期封装。
- StoragePaths、单飞文件索引、孤儿扫描、缓存目录单建；告警唯一键。
- 退出：切换维度模型后搜索正确/可重建；rn==1 回归；N+1 查询计数测试；并发导入不 500。

### Phase 6：前端运行时与接线（M7）
- apiCall 选项、composables、SSE 游标与失效通知。
- 各页面替换：Login、ModelAccess、AiAccess、Crawl、Pipeline、Overview/Assets 激活刷新、FollowedCreators、Accounts、Settings。
- 清理：design-preview、dangerouslyUseHTMLString、重复回车、英文枚举、假复制。
- 退出：`bun run check && bun run lint`、bun test（composables）、手测关键路径（含局域网 http 下复制、离线错误 toast 静默、keep-alive 刷新）。

### Phase 7：运维统一（M8）
- `app/ops` 全部模块 + `scripts/ops.py`；脚本改为薄封装；updater 边车复用同一套。
- 发布状态机与 local release 目录/current 指针；备份恢复一致性；envfile；health；archive；services；compose profile helper；`.env.example`。
- 退出：pytest 覆盖 backup/restore/env/tar/health/upgrade 回滚；在测试目录模拟 systemd/pidfile；`docker compose --env-file .env.example config` 断言；NAS 实机走一次升级和回滚（发版前需用户确认）。

### Phase 8：全量验收与发布
- [已完成 · 本地验收] 跑全量 pytest、前端 check/lint/test、架构护栏清零。
- [已完成 · 本地验收] 按根因逐条对照 80 条发现勾销，更新 known-issues 与本节映射表证据列。
- [已完成 · 已发布] 用户确认后发布 `v1.0.39`（tag commit `398d862f5e6e0c42bc24f1c30b5001ef22230bdc`；GitHub Actions run `49697115539` success；Release https://github.com/ly1713/platform-api/releases/tag/v1.0.39）。
- [已完成 · NAS 真机验收] 按 CLAUDE.md 在 fnOS NAS 升级到 `v1.0.39` 并真机验收（版本、`db_in_sync`、关键端点和真实浏览器事件）；真实升级已完成，生产 NAS 未执行故障回滚演练（避免破坏线上数据，回滚路径由自动化测试覆盖）。

**本地验收结果（2026-12-16）**
- 后端全量：`pytest tests/ -q` → **2135 passed, 2 skipped, 43 warnings in 282.85s**。
- 架构护栏：`pytest tests/architecture tests/test_egress_boundary.py -q` → **25 passed**；`tests/architecture/baselines.py` 全部白名单为空。
- 前端：`bun run check` 通过、`bun run lint` 通过、`bun test` → **10 pass / 0 fail / 56 expect() / 7 files**。
- 说明：以上为本地自动化验收；发布后的 NAS 真机验收结果见下。

**发布与 NAS 真机验收结果（2026-12-16）**
- 发布版本：`v1.0.39`（按仓库规则取最高已发布 `v1.0.38` 的 patch + 1）；镜像 digest：`platform-api` `sha256:b2cf88777b1baf3d130516ee44d861acf6d123d1a94cf38e1507dbaa4fcaaac9`，`platform-api-updater` `sha256:d8cfab7c1e1776738b2c43eb3352c28402a1ca5e1f8ad07634014ce5fe750870`。
- NAS：`.env` 已 pin `PLATFORM_VERSION=v1.0.39` / `PLATFORM_UPDATER_VERSION=v1.0.39`（备份 `.env.bak-v1.0.39-20261216T015953Z`）；`db`、`platform-api`、`platform-worker`、`platform-updater` 全部运行 `v1.0.39`，健康检查通过；启动日志完成 `0040 -> 0044` 迁移，无 ERROR/traceback。
- 版本接口：`/api/system/version` → `app_version=v1.0.39`、`git_commit=398d862f5e6e0c42bc24f1c30b5001ef22230bdc`、`db_revision=0044`、`db_head=0044`、`db_in_sync=true`。
- 真机只读验收：`acceptance_release_nas.py` **41/41**（9 页面 × 2 视口、17 张截图，console_errors/page_errors/api_5xx 均为 0，FE14 凭证 label 实测为 `SESSDATA` / `bili_jct`）；`acceptance_call_log_readability.py` **18/18**（只读模式 5 项 SKIP：未造种子数据/无失败或拒绝记录）；`acceptance_semantic_search_nas.py` **29/29**（生产未配置嵌入模型是既定状态：10123 条素材、未建索引；验证未配置态提示、409 文案与 390px 布局）。
- 证据目录：`/www/wwwroot/xsai-workbench/platform-api/docs/plans/evidence/2026-12-16-release-v1.0.39/`（含 `pre-upgrade.txt`、`upgrade.txt`、`post-upgrade-health.txt`、`release-acceptance.txt`、`call-log-acceptance.txt`、`semantic-acceptance.txt`、`logout.txt` 及 `release/`、`call-log/`、`semantic/` 的 `report.json` 与截图）。

---

## 六、防回退护栏

1. **架构测试**（`tests/architecture/`）
   - 除 `app/core/egress.py` 外禁止直接 httpx/socket 外部请求。
   - 除 `app/core/proc.py` 外禁止 `subprocess.run/Popen` 和同步 ffmpeg 出现在 services/workers/modules。
   - 每个路由必须有声明式 Action；策略表覆盖检查。
   - 每个 job_type 必须注册 JobSpec，所有入队必须走 `enqueue`。
   - 前端静态检查：表单内禁止重复 `@keyup.enter` 提交、禁止 `navigator.clipboard` 直接调用、禁止 `dangerouslyUseHTMLString`（白名单为空）、禁止生产路由注册 design-preview。
2. **不变式测试**：DB 部分唯一索引并发测试（双会话/双线程）；dedup key 稳定；QR 并发轮询；claim 并发；工作流双注册；WAL 在线备份一致性；恢复失败保留原数据。
3. **契约测试**：模型协议请求体快照（能力过滤）；平台适配器错误码；外部拆解/理解契约归一；compose env 解析；health 断言版本与 db_in_sync。
4. **查询计数测试**：导出、重排、报告固定查询次数，防 N+1 回归。
5. **迁移测试**：alembic 从上一版本升级到 head（PG 与 SQLite），含重复数据清理。

---

## 七、迁移与兼容

- **Alembic**：每阶段自带迁移（PG/SQLite 同一套）；新增列可空或有默认；唯一索引前先跑数据清理/合并并输出清理报告。
- **嵌入**：迁移只加列，不立即重算；旧行 spec 为空视为未索引，新模型启用时后台重建，界面显示覆盖率。
- **API 兼容**：`left_empty`、事件字段、错误 409 均为新增/改进；前端先兼容旧响应再切换。破坏性变更只发生在确认后的版本内并写入升级说明。
- **桌面版**：状态迁移、备份（SQLite 在线备份）在桌面模式和 NAS 模式共用同一代码路径。
- **配置**：`.env.example` 修正只影响新安装；`doctor` 对已有 `PLATFORM_SERVE_FRONTEND=false` 的 Docker 部署给出提示，不擅自改用户文件。
- **回滚**：每阶段独立提交，可单独回退；不依赖未发布的前端与后端混跑。

---

## 八、明确不做与风险

**不做**
- 不替换队列/工作流引擎，不引入 Celery/Redis/新框架。
- 不做视觉改版或新设计系统（仓库无 PRODUCT.md/DESIGN.md，沿用 Element Plus 与现有布局，只补交互状态）。
- 不把 bash 脚本文档/参数语义推倒重来，只把实现下沉到 `app/ops` 并保持入口兼容。
- 不为单条发现另起特例代码；发现新问题先进根因池，能归入现有机制就归入。

**风险与对策**
- 并发约束变更：先清理历史重复数据，迁移可重复执行；上线前在副本库演练。
- 事件/SSE 语义变化：服务端兼容无游标旧客户端，前端灰度按旧行为兜底。
- local 发布改成 release 目录：为已有 pidfile 安装提供一次迁移脚本，保留原数据目录不动。
- 模型能力判断：保留手动覆盖入口，避免目录数据滞后造成不可用。
- 外部 Agent 契约：新字段全部可选并保留原始 payload，老版本外部 agent 回传仍可入库但会被标记缺字段。

---

## 九、验收标准

1. 80 条发现逐条有对应机制与测试（映射表勾销）。
2. `pytest` 全绿（现有 1869 + 新增），`bun run check && bun run lint` 通过，架构护栏无白名单遗留。
3. 关键真机场景：operate Key 访问供应商凭证端点被拒；切换嵌入模型后语义搜索正确并显示需重建；stale 任务能关闭步骤；外部拆解停 parked 且人工触发可完成；重扫冲突返回 409 不破坏会话；升级失败自动回滚且服务在线；备份恢复中断不丢原数据。
4. 发布后在 fnOS NAS 更新并用真实端点/真实数据/真实浏览器事件验收，记录命令输出与截图（是否发版由用户确认）。

> **当前状态（2026-12-16）**：标准 1、2 已由本地自动化验收满足；标准 3 中可自动化的崩溃/冲突/回滚场景已由回归测试覆盖；标准 4 已在发布 `v1.0.39` 后于 fnOS NAS 完成（`/api/system/version` 为 `v1.0.39` / `db_revision=0044` / `db_in_sync=true`；真机只读验收 release 41/41、call-log 18/18、semantic 29/29，无 console/page error/5xx）。生产 NAS 的故障回滚演练未执行（避免影响线上数据，回滚路径由自动化测试覆盖）。
