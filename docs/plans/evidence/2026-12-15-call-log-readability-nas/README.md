# 「AI 接入 → 调用日志」人话化 · NAS 生产实例 v1.0.38 验收证据

验收脚本：`platform-api/scripts/acceptance_call_log_readability.py`（**只读**：不造数据、不改任何配置）

运行方式：

```bash
ACCEPTANCE_BASE=http://192.168.2.4:9100 \
ACCEPTANCE_TOKEN=<管理员会话 token> \
ACCEPTANCE_EXPECT_VERSION=v1.0.38 \
.venv/bin/python scripts/acceptance_call_log_readability.py
```

环境：NAS 自托管生产实例（`fnos`，`/vol1/1000/docker/platform-api/src`），
升级前 `v1.0.37` → 升级后 `v1.0.38`，镜像摘要：

- `ghcr.io/ly1713/platform-api:v1.0.38` → `sha256:c224b7df855357ae77133fe164393ccb4db7fc211a4499d21573e836c502cd2f`
  （`org.opencontainers.image.revision=7c0e3627721dd9cfb508140d29c9b5c2089bdd99`）
- `ghcr.io/ly1713/platform-api-updater:v1.0.38` → `sha256:8cbd96c9fe32c0faa84520829933d8a47654e1c5b102a6e3a911e428e0bfd815`
  （同上 revision）

本目录产物 `report.json`（**18 项检查全 PASS**，5 项按数据情况 SKIP）与 4 张截图。

## 升级步骤与结果

```text
cd /vol1/1000/docker/platform-api/src
cp -a .env .env.bak-v1.0.38-<timestamp>
PLATFORM_VERSION=v1.0.38 PLATFORM_UPDATER_VERSION=v1.0.38 docker compose --profile updater pull
# 把 .env 的 PLATFORM_VERSION / PLATFORM_UPDATER_VERSION 钉到 v1.0.38（原值 v1.0.37）
docker compose --profile updater up -d
```

- 3 个容器全部 `Up`（api healthy / updater healthy / worker running），镜像均为 `v1.0.38`。
- `/api/system/version`：

```json
{"app_version":"v1.0.38","git_commit":"7c0e3627721dd9cfb508140d29c9b5c2089bdd99",
 "build_time":"2026-12-15T16:36:03Z","version_source":"release_image",
 "db_revision":"0040","db_head":"0040","db_in_sync":true}
```

- 升级后 10 分钟内 api / worker / updater 日志无 error / traceback / exception。

## 验收覆盖（真实浏览器事件，只读）

| 段 | 验的是什么 | 结果 |
|----|-----------|------|
| 版本 | `app_version=v1.0.38`、`db_in_sync=true` | PASS |
| 折叠行 | 生产日志渲染成五列；行高 ≤ 90px（实测 62px）；结果全是中文（成功）；「谁在调」是 Key 名 `mac-local-admin-full` 而非数字；参数翻成 `素材 #10080`，无 `None` / `key=value`；耗时 `2 毫秒` | PASS |
| 展开详情 | 点行展开：工具标识 `get_asset_comments`、原始参数 `asset=10080`、动作说明「分页读取素材的热门评论」、调用方、记录编号；展开行 79px、无横向溢出；再点收起 | PASS |
| Key 筛选 | 按 `mac-local-admin-full` 筛选 → 100 条且全是这把 Key；下拉框清除按钮恢复全部 | PASS |
| 窄屏 | 390×844 整页 `docOverflowX=0`、表格在容器内横滚、展开详情不溢出 | PASS |
| 控制台 | `console_errors=[]`、`page_errors=[]`、`api_5xx=[]` | PASS |

跳过（如实记录，生产库当前数据不满足条件）：带名字的 Key 种子断言（只读模式不造数据）、
失败 / 被拒绝记录解释（生产日志当前全是成功记录）、按结果筛选与筛选为空空态
（生产日志只有一个结果，无法筛出子集）。失败 / 被拒绝 / 空态 / 种子数据断言已在开发实例
（`docs/plans/evidence/2026-12-15-call-log-readability/`，34/34）用真实数据验过。

## 接口回归

- `GET /api/ai/call-logs` 返回新字段：`key_name=mac-local-admin-full`、`key_prefix=sk-bNP7dgW`、
  `action=查看素材评论`、`action_summary=分页读取素材的热门评论`，原始 `tool` /
  `params_summary` / `duration_ms` 仍在。
- `GET /api/system/version`、`/api/ai/keys`、`/api/ai/call-logs`、`/api/model-access/assignments`
  均 200；`/api/skills/accounts` 用管理员会话 token 访问回 401（设计如此，需 API Key）。
- 验收临时管理员 token 已 `POST /api/auth/logout` 注销，随后
  `/api/model-access/assignments` 回 401（另做一次发新 token → logout → 401 的确认）。
- 生产库数据未被验收改动：没有创建 Key、没有新增调用日志。

## 截图

- `log-collapsed.png` — 生产日志折叠态（真人数据人话化）
- `log-expanded.png` — 展开详情（原始参数与调用方）
- `log-filtered.png` — 按 Key 筛选
- `log-narrow-390.png` — 390px 窄屏
