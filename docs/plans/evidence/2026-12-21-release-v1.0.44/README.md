# v1.0.44 发布与 NAS 真机验收证据（2026-12-21）

## 背景

NAS 上的星采页面是局域网明文 `http://192.168.2.4:9100`，而「用星算助手一键导入」按钮此前只在 HTTPS 或本机回环地址下启用（`AiAccess.vue` 的 `secureOrigin`），星算助手桌面端也只接受 HTTPS / 回环地址。用户在现场看到按钮置灰，经确认选择「放宽局域网 HTTP」方案：

- **星采（platform-api，已发布 `v1.0.44`）**
  - 新增 `web/src/utils/pairOrigin.ts`：`pairOrigin()` 接受 HTTPS，以及本机回环 / 局域网私有网段（`127/8`、`10/8`、`172.16/12`、`192.168/16`、`[::1]`）的 HTTP 地址；公网 HTTP 仍返回空。
  - `web/src/pages/AiAccess.vue` 改用 `pairOrigin()`：局域网私有 HTTP 下「用星算助手一键导入」按钮启用；弹窗增加「当前是局域网明文 HTTP…请只在可信网络里使用」风险提示，不再显示「桌面端会拒绝连接」。
  - 新增 `web/src/utils/pairOrigin.test.ts`（17 个 origin 的通过/拒绝用例）。后端 API 与数据库结构未改动（仍为 `0049`）。
- **星算助手桌面端（分支 `fix/kb-import-lan`，提交 `c0423c629`，未合并/未发布）**
  - `electron/externalDeeplink.ts` 与 `src/hooks/useExternalDeeplink.ts` 的 `kb-import.address` 正则同步放宽：HTTPS 或上述私有网段/回环 HTTP，拒绝公网明文、带路径、带 `@` 的地址。
  - `AgenticX/agenticx/brain/external_source.py` 新增 `_local_http_host()`，用 `ipaddress` 的 `is_loopback or is_private` 判定本机/局域网私有 HTTP；`endpoint_url()` 文案同步更新。
  - `src/pages/MotherAgent/knowledge/workspace/ExternalImportPanel.tsx` 提示文案更新为允许「本机回环 / 局域网私有地址（仅限可信局域网，明文传输）」。
  - 同步更新 `electron/externalDeeplink.test.ts`、`src/hooks/useExternalDeeplink.test.ts`、`src/hooks/useExternalDeeplink.dom.test.tsx`、`AgenticX/tests/brain/test_external_import.py`。

## 本地验证

- platform-api（合并后 `main` 上重跑）：
  - `pairOrigin.test.ts` → `pairOrigin OK (17 origins)`
  - `web`: `npm run typecheck` 通过；`npm run lint` 通过
  - `pytest tests/test_knowledge_pair.py tests/test_audit_ui_styles.py -q` → **10 passed**
- 星算助手桌面端（worktree `fix-kb-import-lan`，基于 `8647857`）：
  - `npm run check`：typecheck、各类 node 测试与 `vitest` 全部通过（`1727 passed | 3 skipped` 测试文件，`17376 passed | 21 skipped` 用例）；唯一失败步骤是 `test:agenticx-python` 未找到带 pytest 的 venv（环境变量缺失），该步骤单独用 `XINGSUAN_AGX_RUNTIME_DIR=/home/ztb/.xingsuan-dev/agx-runtime npm run test:agenticx-python` 重跑 → **932 passed, 1 skipped**（117.73s）。
  - `gate.py 8647857...` → `errors=[]`；追加的定向测试回执 `npm test -- electron/externalDeeplink.test.ts src/hooks/useExternalDeeplink.test.ts src/hooks/useExternalDeeplink.dom.test.tsx` → **3 files / 24 passed**，`gate_test_rc=0`。

## 发布

- 版本：`v1.0.44`（最高已发布 `v1.0.43` patch + 1）
- platform-api `main` 提交：`de0fbf7cde22f1258d315166953414a452d314cd`（合并 `fix/knowledge-lan-http` `0b72758`）
- GitHub Actions run：`50862517807`（success；test 17:51:42 → 17:57:36，build 17:57:43 → 18:08:09）
- GitHub Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.44
- 镜像 digest（NAS `docker image inspect` 核对一致）：
  - `ghcr.io/ly1713/platform-api:v1.0.44` → `sha256:9843b65723dbb30e01bf834a971b25cb255800d8199cf41c79dd26fc460e2e2d`
  - `ghcr.io/ly1713/platform-api-updater:v1.0.44` → `sha256:70d63621d8ecfa34b0a9dd9263a20d3dbbee4e4fcfeaf9e7624749d369ed55cf`

## NAS 升级（手动）

- 升级前：主栈 `v1.0.43`（commit `cf277d8…`，DB `0049`，`db_in_sync=true`），MCP 栈 `v1.0.43`；主栈与 MCP `.env` 的 `PLATFORM_VERSION` 均为 `v1.0.43`
- `.env` 备份（主栈 + MCP）：`.env.bak-v1.0.44-20261221T175639Z`
- 预升级备份（updater 容器 `_do_backup("v1.0.43")`，17:54:14 → 17:57:48）：`/backups/backup-v1.0.43-20261221T175432Z.tar.gz`
  - 659933753 字节；sha256 `d13fc7571f6b2ea4aa30495e320a1009ef20924eabf7cf4f12d196409569c8f6`，`sha256sum -c` OK
  - 成员：`manifest.json` / `db.dump` / `data.tar.gz`，manifest `version=v1.0.43`
  - 宿主路径：`/vol1/docker/volumes/platform-api_platform-backups/_data/backup-v1.0.43-20261221T175432Z.tar.gz`
- `.env` pin：主栈 `PLATFORM_VERSION=v1.0.44`、`PLATFORM_UPDATER_VERSION=v1.0.44`（updater 容器 `write_pinned_version`）；MCP `PLATFORM_VERSION=v1.0.44`
- 拉取与重建：`docker compose --profile updater pull`（18:09:06 → 18:11:27，二次校验 pull rc=0）→ `up -d`（18:11:53 → 18:12:57，api/worker/updater Recreated，db 不动）→ 全部 Started，api/updater healthy
- 数据库迁移：启动日志 `alembic upgrade head` 无新迁移（`0049 → 0049`）
- 升级后版本：`/api/system/version` → `v1.0.44` / commit `de0fbf7cde22f1258d315166953414a452d314cd` / `db_revision=0049` / `db_head=0049` / `db_in_sync=true`
- MCP 独立栈：`v1.0.43 → v1.0.44`（18:13:18 → 18:13:35），容器 healthy，版本接口一致，未鉴权访问 `/mcp` 返回 `401`（`/mcp` 经 NAS 回环 `127.0.0.1:9101` 检查；本机直连 NAS 9101 被拒）
- 升级后健康：api/worker/updater/mcp 日志 `ERROR|Traceback` 行数均为 `0`；`idle in transaction = 0`；验收后容器全部 healthy

## 真机验证结果

### 通用只读回归

- `scripts/acceptance_release_nas.py`（系统 Chrome `/usr/bin/google-chrome` headless；脚本默认的 Playwright `chromium-1243` 路径在本机不存在）→ `passed=true`，checks **41/41** 通过
- `console_errors=0`、`known_avatar_errors=0`、`page_errors=0`、`api_5xx=0`，17 张截图（`release/report.json` 与 `release/`）

### 本次改动专项验收（16/16 通过）

- **版本**：接口 `v1.0.44`、commit `de0fbf7…`、DB `0049`、`db_in_sync=true`
- **知识库配对全链路（临时凭证，已清理）**：
  - `POST /api/knowledge/pair` → 200，一次性码长度 43，响应头 `Cache-Control: private, no-store`
  - `POST /api/knowledge/pair/exchange`（无 Bearer）→ 200，幂等返回 `scopes=["knowledge"]` 只读密钥（id=12），响应头 `no-store`
  - knowledge 密钥访问 `/api/knowledge/capabilities` → 200（versions `[1]`）；访问 `/api/assets` → 401（不可越权）
  - 同码二次兑换 → 410；无效码 → 404
- **真实浏览器 UI（NAS 生产页面 `http://192.168.2.4:9100`，Playwright，1440×900）**：
  - 页面来源 `http://192.168.2.4:9100`
  - `/#/ai`「连接知识库」弹窗：「用星算助手一键导入」按钮 `disabled=false`（不再置灰）
  - 弹窗提示包含「当前是局域网明文 HTTP…请只在可信网络里使用」，不含「桌面端会拒绝连接」
  - `console_errors=0`、`page_errors=0`、`api_5xx=0`；截图 `ui-ai-lan-pair-enabled.png`

### 现场清理与安全

- 临时知识库密钥（id 12）：`DELETE /api/ai/keys/12` → 200；吊销后访问 `/api/knowledge/capabilities` → 401；DB `api_key` 中 id=12 `enabled=false`、`scopes=["knowledge"]`
- 临时管理员 token：`POST /api/auth/logout` → 200 `{"ok":true}`；旧 token 访问 `/api/assets` → 401
- token / API key / 配对码明文未写入任何证据文件；本地临时 token 文件与验收脚本已删除
- 验收后健康：容器全部 healthy，`idle in transaction = 0`，四容器日志 `error_lines=0`；`job_queue` 有 1 个运行中的 transcribe 任务

## 未验证 / 遗留

- **星算助手桌面端修复尚未发布**：`fix/kb-import-lan`（`c0423c629`）只完成本地提交与本地测试，未合入桌面端 `main`、未发布。当前 NAS 上星采页面按钮已可用、会生成 `xsai://kb-import?...` 深链，但**用户已安装的旧版星算助手仍会拒绝局域网 HTTP 地址**；需用户明确授权桌面端发版（唯一发布通道 Hermes `xs-release`）并做真机端到端验收后，用户侧一键导入才会真正走通。
- **桌面端 `main` 工作树仍被另一会话占用**：`/www/wwwroot/nexai/xingsuan-desktop/app` 有未提交的 UI/UX 改动（含 `ExternalImportPanel.tsx`、知识库工作区多个文件等），因此本分支未合并，待工作树清理后再合入。
- **桌面端真实渲染与 Windows 真机验收未做**：没有操作共享桌面开发实例的授权，也未发布新桌面版本；桌面端 UI 渲染、深链真实唤起、AgenticX 对 NAS `http://192.168.2.4:9100` 的配对调用均未在真机/真窗口验证。
- 未做真实备份恢复演练；备份只做了 sha256、成员与 manifest 校验。
- NAS 主栈本地定制 compose 未改动。

## 文件索引

- `pre-upgrade.txt`：升级前版本、容器、`.env` pin、备份列表与数据库快照
- `env-backup.txt`：升级前主栈与 MCP `.env` 备份记录
- `backup.txt`：预升级备份文件、sha256 校验、成员与 manifest
- `pin.txt`：主栈与 MCP `.env` 版本 pin 写回记录
- `pull.txt` / `upgrade.txt`：镜像拉取与主栈重建记录
- `post-upgrade-health.txt`：升级后版本、容器、digest、启动日志、日志错误扫描与 idle-in-tx
- `mcp-upgrade.txt`：MCP 独立栈升级记录
- `post-acceptance-health.txt`：验收后容器（含 MCP healthy）、版本、MCP 版本与 `/mcp` 401、日志错误扫描、idle-in-tx 与队列状态
- `release-acceptance.txt` + `release/`：通用只读验收摘要、报告 JSON 与 17 张截图
- `targeted-acceptance.txt` / `targeted-acceptance.json` + `ui-ai-lan-pair-enabled.png`：本次改动专项验收（16/16）与截图
- `release.json`：GitHub Release 元数据
- `ci-run.json`：GitHub Actions run `50862517807` 作业与步骤结果
- `logout.txt`：临时 token 注销与失效验证
- `final-db.txt`：验收后数据库状态（临时密钥 id 12 已吊销、配对记录、计数、转录分布、活动任务）
