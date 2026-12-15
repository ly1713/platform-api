# 「AI 接入 → 调用日志」人话化 · 验收证据

验收脚本：`platform-api/scripts/acceptance_call_log_readability.py`
运行方式：

```bash
ACCEPTANCE_BASE=http://127.0.0.1:5173 \
ACCEPTANCE_TOKEN=<管理员会话 token> \
ACCEPTANCE_SEED=1 \
.venv/bin/python scripts/acceptance_call_log_readability.py
```

环境：开发实例（FastAPI `platform-api-dev.service` 127.0.0.1:9100 + Vite 5173）、
PG 容器 `platform-pg-dev`(5433)、开发库原始 13 条日志 / 0 把 Key。
本目录产物 `report.json`（**34 项检查全 PASS**，`console_errors=[]`、`page_errors=[]`、
`api_5xx=[]`）与 4 张截图。

> 脚本不带 `ACCEPTANCE_SEED=1` 时跑只读模式（用于 NAS 生产库，不造数据）；
> 验收临时 Key 在正常结束与中途异常时都会在 `finally` 里吊销（跑完已
> `DELETE /api/ai/keys/9`，`seeded_key_revoked=true`）。开发库验收后已清回
> 13 条日志 / 0 把 Key。

## 用户问题 → 这次改了什么

用户原话：「这个有一个调用日志做的非常的潦草 普通人根本看不懂 你来做一下优化」。

旧版「AI 接入 → 调用日志」把机器字段直接铺在表格里：

| 列 | 旧版看到的 | 普通人卡在哪 |
|----|-----------|-------------|
| 谁在调 | `key_id=3` 一个数字 | 分不清是哪把 Key；Key 删了也不知道 |
| 做了什么 | `search_assets`、`agent.claim_breakdown` | 英文标识，不知道是干嘛的 |
| 参数 | `platform=douyin kw=露营 cat=None sort=latest` | Python 的 `None`、`key=value` 拼接串 |
| 结果 | `ok` / `error` / `denied` | 英文，且不知道失败/被拒意味着什么 |
| 耗时 | `137`（毫秒） | 裸数字 |

对应改动：

- **后端人话目录（单一来源）**：新增 `app/core/call_log_catalog.py`，把源码里
  所有写调用日志的动作（41 个 skill 工具、11 个 `agent.*`、24 个模型接入动作）各配
  中文短名 + 一句话说明；`describe(tool)` 对未登记的工具如实回显原标识、说明留空，
  不编名字。`tests/test_ai_call_logs.py` 用 AST 扫描 `app/api/*.py` 的
  `_log` / `_api_log` 调用，**新加日志动作漏登记会直接失败**，目录里也不许留死条目。
- **接口补齐名字**：`GET /api/ai/call-logs` 返回新增字段 `action`（中文短名）、
  `action_summary`（动作说明）、`key_name`、`key_prefix`；Key 名字一次批量查完
  （有测试钉住只查 1 次 Key 表，防回退成 N+1）；Key 被删 / 网页会话（`key_id`
  为空）时如实回空。
- **前端展示层翻译**：新增 `web/src/utils/callLog.ts`（60 个用例的
  `callLog.test.ts` 全部通过），只做展示层翻译、不改不丢原始值：
  参数串按 `key=` 切分翻成「平台：抖音 · 关键词：露营 · 排序：最新入库」，
  `None` / 空值直接隐藏，编号类显示「素材 #12」，裸平台名 / `平台:关键词` /
  链接 / 会话 ID 各自翻成人话；结果 `ok/error/denied` → 成功 / 失败 / 被拒绝
  （带颜色徽标）；耗时 137 → `137 毫秒`、1500 → `1.5 秒`；
  「谁在调」显示 Key 名字（已删除的 Key #N / 管理员网页会话）。
- **表格重做**：`web/src/pages/AiAccess.vue` 调用日志 tab 改成「时间 · 谁在调 ·
  做了什么 · 结果 · 耗时」五列 + 详情按钮；点行展开详情区（动作说明、
  失败/被拒绝一句解释、工具标识、原始参数原样保留、调用方名字+编号+前缀、
  毫秒数、记录编号），排错的人仍能查原始值；顶部加了刷新按钮、结果筛选、
  Key 筛选（选项从现有日志动态生成）、「共 N 条（全部 M 条）」计数；
  筛选为空有空态说明 + 「清除筛选」；390px 窄屏整页不溢出、表格在容器内横滚。

## 验收实测（34/34 PASS）

- 折叠态每行 ≤ 90px（实测 62px），「谁在调」不是裸数字、参数无 `None` /
  `key=value` 原始串、耗时全是人话。
- 种子数据断言：带名字的 Key 显示名字；`查看账号列表` 这种中文动作名；
  `平台：抖音 · 关键词：露营 · 排序：最新入库`；`素材 #999999999`；
  `失败` / `被拒绝` / `管理员网页会话`；`条数：20`。
- 展开详情：≤ 280px（实测约 101px 窄屏），无横向溢出；原始参数原样保留
  （含 `cat=None`），工具标识仍是 `search_assets`，动作说明取自后端清单，
  调用方写全「名字（前缀 …，编号 #id）」；失败/被拒绝各有一句解释；
  再点收起详情行消失。
- 筛选：按结果 `失败` 只剩失败记录（3 条 / 全部 19 条，徽标写成
  「共 3 条（全部 19 条）」）；叠加一个没有失败记录的 Key → 空态 +
  「清除筛选」点击后恢复全部；按 Key 筛选只剩这把 Key 的 5 条；下拉框自带
  清除按钮也能恢复。
- 390×844：整页 `docOverflowX=0`、表格在容器内横滚、展开详情不溢出。
- 全程真 Chromium 真实鼠标事件驱动；`console_errors=[]`、`page_errors=[]`、
  `api_5xx=[]`。

## 截图

- `log-collapsed.png` — 折叠态列表（人话化后的五列）
- `log-expanded.png` — 展开详情（原始参数与调用方信息）
- `log-filtered.png` — 按结果=失败筛选后的计数与列表
- `log-narrow-390.png` — 390px 窄屏 + 展开详情
