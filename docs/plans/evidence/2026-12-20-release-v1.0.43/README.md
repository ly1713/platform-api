# v1.0.43 发布与 NAS 真机验收证据（2026-12-20）

## 背景

本次发布把仓库里积压的未合并分支与未提交改动全部并入 `main` 后发布：

- **任务终态与内容事实分类（`87338d7`）**：`finalize_job` 支持 `skip_reason`、取消后的迟到结算不回写终态；`sync_run`/`crawl_run` 区分 `skipped` 与部分失败，鉴权失效/风控冷却分别映射重试策略；转录无音轨/无人声投影为 `no_speech`；下载失败统一分类码与非视频守卫；跳过原因贯穿工作流、素材状态、看板与前端；平台级 + 账号 `all` 键统一风控冷却；模型输出 JSON 容错解析；新增回归测试。该提交把工作区此前未提交的这批改动整理入库（`87338d7`）。
- **知识库隔离导出与一次性配对（`feat/knowledge-pair`，合并 `044756b`；配对接口 `a1377f5`）**：
  - `0047` 新增 `knowledge_export` / `knowledge_entry`；`0048` 新增 `knowledge_change` 与 7 张表的 `kb_touch_*` 触发器；`0049` 新增 `knowledge_pair`；
  - 只读 `knowledge` 范围 API Key、导出快照与增量变更标记；
  - `POST /api/knowledge/pair`（管理员，返回一次性码，`Cache-Control: no-store`）+ 公开 `POST /api/knowledge/pair/exchange`（换取 `scopes=["knowledge"]` 只读密钥，重复使用 410、无效码 404），供星算桌面端「用星算助手一键导入」。
- **海外平台接入（`feat/overseas-platforms`，合并 `44bc771`）**：接入 YouTube / X / Reddit（凭证字段、凭证体检、来源同步、搜索、下载、指标），升级 `yt-dlp` 并引入 `yt-dlp-ejs`，前端接入平台图标并清理硬编码平台清单。合并时解决 `app/modules/content_metrics.py` 与 `app/workers/handlers.py` 两处冲突。
- **样式审计修复（`cf277d8`）**：知识库配对弹窗残留未定义样式的 `pair-hint` class，合并后全量测试 `tests/test_audit_ui_styles.py` 失败；删除无用 class，渲染不变。

## 本地验证

- 后端全量测试（`cf277d8` 上重跑）：`pytest tests/ -q` → **2371 passed, 2 skipped**（修复样式审计前为 1 failed + 2370 passed，失败项即下方样式审计）
- 样式审计专项：`tests/test_audit_ui_styles.py` → **5 passed**
- 前端：`scripts/generate_api_types.py --check` 通过；`npm run typecheck`、`npm run lint` 通过；`bun test` → **10 pass / 0 fail**
- 分支：`feat/knowledge-pair`、`feat/overseas-platforms` 合并后已删除；worktree 已移除；`main` 与 `origin/main` 同步

## 发布

- 版本：`v1.0.43`（最高已发布 `v1.0.42` patch + 1）
- 代码提交：`cf277d8ad9fcd25940c8edca2e967e7be9a3070a`（含 `87338d7`、`044756b`、`44bc771` 等 20 个提交）
- GitHub Actions run：`50576370982`（success；test 03:35:25 → 03:40:51，build 03:40:58 → 03:52:08）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.43
- 镜像 digest（NAS `docker image inspect` 核对一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.43` → `sha256:6b82351c9223069e84672082bdbf2b11f4cfaa6ac01a65295abdc3bf9115d23e`
  - `ghcr.io/ly1713/platform-api-updater:v1.0.43` → `sha256:67d2c5088ccc1b0bf6a4427086857a6c397b0483701a93dcdbb528f6b4fdeb21`

## NAS 升级（手动）

- 升级前：主栈 `v1.0.42`（commit `cd259ff1d09c80e56878a302c0fbd1004ab890b8`，DB `0045`，`db_in_sync=true`），MCP 栈 `v1.0.42`，主栈与 MCP `.env` 的 `PLATFORM_VERSION` 均为 `v1.0.42`
- `.env` 备份（主栈 + MCP）：`.env.bak-v1.0.43-20261220T035252Z`
- 预升级备份（updater 容器 `_do_backup("v1.0.42")`）：`/backups/backup-v1.0.42-20261220T035258Z.tar.gz`
  - 612345582 字节；sha256 `70b9fbf0ba35bb851bb89391e6be6b873bf6f316567e8234d2aa02f708a239fd`，`sha256sum -c` OK
  - 成员：`manifest.json` / `db.dump` / `data.tar.gz`，manifest `version=v1.0.42`
- `.env` pin：主栈 `PLATFORM_VERSION=v1.0.43`、`PLATFORM_UPDATER_VERSION=v1.0.43`；MCP `PLATFORM_VERSION=v1.0.43`
- 拉取与重建：`docker compose --profile updater pull`（Pulled）→ `up -d`（api/worker/updater 重建，db 不动）→ 全部 Started，api/updater healthy
- 数据库迁移（api 启动时 `alembic upgrade head`）：`0045 → 0046 → 0047 → 0048 → 0049` 全部成功
  - `0046` 回填：`transcribe_status` 中 `done 7573 → 7541`、`no_speech 0 → 32`，`empty_done_asset=0`
  - `0047–0049`：`knowledge_change`、`knowledge_entry`、`knowledge_export`、`knowledge_pair` 建表；`kb_touch_*` 函数 7 个、触发器 7 个（`information_schema.triggers` 按事件展开 21 行）；`knowledge_change` 初始 10293 行（`stamp=initial` 10280 行）
- 升级后版本：`/api/system/version` → `v1.0.43` / commit `cf277d8...` / `db_revision=0049` / `db_head=0049` / `db_in_sync=true`
- MCP 独立栈：`v1.0.42 → v1.0.43`，容器 healthy，版本接口一致，未鉴权访问 `/mcp` 返回 401
- 升级后日志扫描（api/worker/updater）：`error_lines=0`；`idle in transaction` 复查为 0（升级后瞬间 1 行为启动期采样，随后复查 0）

## 真机验证结果

### 通用只读回归

- `scripts/acceptance_release_nas.py`（Google Chrome 149 headless）→ `passed=true`，checks **41/41** 通过
- `console_errors=0`、`known_avatar_errors=0`、`page_errors=0`、`api_5xx=0`，17 张截图（`release/report.json` 与 `release/`）

### 本次改动专项验收（26/26 通过）

- **版本 / OpenAPI**：版本接口 `v1.0.43` / `0049` / `db_in_sync=true`；OpenAPI 含 `/api/knowledge/pair`、`/api/knowledge/pair/exchange`、`/api/knowledge/capabilities` 与 `KnowledgePairCreate` / `KnowledgePairCode` / `KnowledgePairExchange`
- **海外平台能力**：`/api/platforms` 共 9 个平台；YouTube（1 字段 `cookie`）、X（1 字段 `cookie`）、Reddit（5 字段 `client_id/client_secret/username/password/user_agent`）均具备 `creator` 来源与 `keyword_crawl=true`
- **内容事实分类**：`GET /api/assets?transcribe_status=no_speech` 响应头 `x-total-count: 32`，抽样素材 `status.transcribe=no_speech`、`transcript` 全文长度 0，`GET /api/pipeline/assets/{id}` 的 `analyze` 步骤 `status=skipped, skip_reason=empty_transcript`
- **知识库配对全链路（临时凭证，已清理）**：
  - `POST /api/knowledge/pair` → 200，返回一次性码（长度 ≥20），响应头含 `no-store`
  - `POST /api/knowledge/pair/exchange`（不带 Bearer）→ 200，返回 `scopes=["knowledge"]` 只读密钥（id=10）
  - knowledge 密钥访问 `/api/knowledge/capabilities` → 200；访问 `/api/assets` → 401（不可越权）
  - 同码二次兑换 → 410；无效码 → 404；管理员 Key 列表可见 id=10
  - 吊销后 knowledge 密钥访问 `/api/knowledge/capabilities` → 401
- **真实浏览器 UI（NAS 生产页面，Playwright，1440×900）**：
  - `/#/accounts`「新建账号」弹窗含 X / YouTube / Reddit 选项；分别选中后展示对应凭证字段（YouTube Cookie 字符串；X Cookie 字符串；Reddit client_id / client_secret / 用户名 / 密码 / User-Agent）
  - `/#/ai`「连接知识库」弹窗：有「用星算助手一键导入」按钮、非 HTTPS 提示文案；按钮在 HTTP 页面禁用（`secureOrigin` 保护）；`pair-hint` class 数量 0
  - `pageerror=0`、`console error=0`、`/api` 5xx=0
  - 截图：`ui-accounts-overseas.png`、`ui-ai-knowledge-connect.png`

### 现场清理与安全

- 临时知识库密钥（id 10）：`DELETE /api/ai/keys/10` → 200，DB `api_key.enabled=false`（软吊销保留审计行）
- 临时管理员 token：`POST /api/auth/logout` → 200 `{"ok":true}`，旧 token 访问 `/api/assets` → 401
- token / API key / 配对码明文未写入任何证据文件；本地临时 token 文件与验收脚本已删除
- 验收后健康：`alembic 0049`、`idle_in_tx=0`、容器全部正常；api/updater/mcp 日志 `error_lines=0`，worker 有 **2 行 ERROR**（见下）

## 未验证 / 遗留

- **worker 日志 2 行 ERROR：`comment_gate` 对空 `like` 比较抛 TypeError（历史遗留，非 v1.0.43 引入）**
  - 现场：`2026-12-20 04:04:09 ERROR platform.sync 评论入队失败，已忽略（不影响本次同步）`；`sync_service.py:229 → comment_gate.py:96 → comment_gate.py:53`，`if m.comment < min_comments or m.like < min_likes` 中 `m.like=None` 抛 `TypeError`；该异常被 sync_service 捕获，同步本身成功。
  - 原因：B 站「稍后再看 / 收藏夹 / UP 主投稿」三处 `metrics` 字典不含 `like` 字段（`app/modules/bilibili.py:616/661/723`），`normalize_metrics` 写入 NULL；当评论采集门控对该内容排队时触发比较异常。
  - 归属：`comment_gate.py` 自 2026-10-05（`d182e20`）引入，v1.0.42 tag 第 53 行与 v1.0.43 完全相同；本次 `87338d7` 未改 `comment_gate.py` 与 `metrics.py`；DB 中最早已有空 `like` 快照 2026-12-18 20:23:11（v1.0.42 运行期），共 262/51104 行，全部为 bilibili 视频。
  - 影响：仅导致对应订阅本次评论入队被跳过（日志 ERROR），不影响同步、下载、转录；本次不热修，待后续版本处理（详见 `comment-gate-error.txt`）。
- **Reddit 未做真网验收**：本次只在 `/api/platforms` 与前端表单层验证了 Reddit 凭证字段与能力声明；Reddit OAuth 真网抓取/指标未在 NAS 上实测（此前分支记录里也标注为暂未真网验收）。
- **YouTube / X 真网抓取未在本次 NAS 验收中重跑**：本次只验证能力声明与前端表单；此前分支已有真网验收记录（见仓库文档）。
- 未做真实备份恢复演练；备份只做了 sha256、成员与 manifest 校验。
- 封面图 CSP 已知问题延续 v1.0.42（试搜弹窗封面外链被 CSP 拦截），本次未改动。
- 根仓库（`xsai-workbench`）其它子项目杂物未处理：MediaCrawler 2 个未跟踪图片、wechat-article-exporter 1 个本地提交 `214c425`、孤儿分支 `assets`（未合并、保持原样）。
- NAS 主栈本地定制 compose 未改动。

## 文件索引

- `pre-upgrade.txt`：升级前版本、容器、`.env` pin、备份列表与数据库快照（DB 0045、空转录统计、counts）
- `env-backup.txt`：升级前主栈与 MCP `.env` 备份记录
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `pin.txt`：主栈与 MCP `.env` 版本 pin 写回记录
- `pull.txt` / `upgrade.txt`：镜像拉取与主栈重建记录
- `post-upgrade-health.txt`：升级后版本、容器、digest、迁移日志、日志错误扫描（末尾 SQL 报错为临时巡检查询列名写错，非应用错误）
- `db-migration.txt`：迁移 `0049`、`no_speech` 回填结果、知识库表/触发器/函数与内容分布
- `mcp-upgrade.txt`：MCP 独立栈升级与健康检查
- `release-acceptance.txt` + `release/`：通用只读验收摘要、报告 JSON 与 17 张截图
- `targeted-acceptance.txt` / `targeted-acceptance.json` + `ui-accounts-overseas.png` / `ui-ai-knowledge-connect.png`：本次改动专项验收（26/26）与截图
- `release.json`：GitHub Release 元数据
- `ci-run.json`：GitHub Actions run `50576370982` 作业与步骤结果
- `logout.txt`：临时 token 注销与失效验证
- `final-db.txt`：验收后数据库状态（key 10 已吊销、配对记录、计数、活动任务）
- `post-acceptance-health.txt`：验收后容器、日志错误扫描、版本与 `idle in transaction`
- `comment-gate-error.txt`：验收后 worker 2 行 ERROR 的 traceback 摘要、空 `like` 统计与归属核查
