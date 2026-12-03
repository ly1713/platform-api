# 模型能力改为「照抄开源能力表」验收记录（2026-12-03）

## 验收环境

- 隔离实例：`127.0.0.1:9190`，空 sqlite 库，独立 `PLATFORM_DATA_DIR=/tmp/xscat/work`，
  `PLATFORM_SERVE_FRONTEND=true` + 已构建前端产物。
- 启动脚本显式 `unset OPENAI_API_KEY OPENAI_BASE_URL DASHSCOPE_API_KEY LLM_API_KEY LLM_BASE_URL LLM_MODEL`。
  不 unset 的话宿主机变量会漏进来，触发旧 `llm_*` 认领分支，验的就不是新装实例了。
- 账号：真实星算账号（凭据只在环境/请求体内，未落库、未进仓库）。
- 浏览器：真实 Chromium（Playwright），无假站点。

## 登录后能力结论（34 行略，完整 44 行见终端记录）

```
status: ok | message: 已接入 44 个模型，能力来自模型能力表；需要实测可在页面上对单个模型重新检测
model_count: 44 | key_created: False
probe_requested: {}
assign_pending: []
状态分布: {'not_applicable': 14, 'catalogued': 29, 'untested': 1}
```

- `failed` = 0。上一版 44 个模型里 36 个 `failed`，其中 2 个是向量/重排、4 个是图片生成、
  7 个是视频生成——本就不吃对话请求，现在标成「非对话模型」而不是红字失败。
- `omni` 是 `untested`：models.dev 没给它的 `type`，说「未检测」比编一个结论诚实。

## 页面验收（真 Chromium）

- 表格 44 行，状态标签分布：`非对话模型 14 / 已对照能力表 29 / 未检测 1`。
- 能力徽章带 `（能力表）` 后缀，`title` 给依据句，例如：
  `内置能力表：文字、看图；不支持自定义 temperature`。
- 点「实测」弹确认框：标题「真机实测这个模型」，正文
  「会真的调用一次上游确认这个模型能否干活，产生极少量费用。当前能力来自内置能力表（models.dev 快照）。
  文字与看图必测；含视频会多一次视频调用。」
- 控制台错误：0。

## 本轮修掉的缺陷

1. `raise_for_status()` 丢掉上游错误正文 → `_upstream_error_message()` 保留 `error.message/code`。
2. 强塞 `temperature: 0` 让 claude 系回 400 → 能力表标 `temperature=False` 时剔除该参数。
3. 视频探针发 `video_url`（OpenAI chat 没有这个类型）→ 改用 `image_url` + `video/mp4` data URI。
4. `finish_reason=tool_calls` 报成「响应内容为空」→ 直接报出原因。
5. 登录响应 `probe_requested`/`assign_pending` 写死 → 按实况回填。
6. **`legacy_llm_migration._ensure_capabilities` 每次启动覆盖 `source=catalog`** →
   `_KEEP_SOURCES` 加入 `catalog`；回归测试证明移除该保护即失败。

## 复现命令

```bash
cd platform-api
python -m pytest tests/test_model_catalog.py tests/test_model_probe.py \
  tests/test_model_protocols.py tests/test_legacy_llm_migration.py -q
```

## 截图

- `shots/09-table-clean.png` — 44 行模型表，能力徽章与状态标签
- `shots/08-dialog-clean.png` — 实测确认框（写明能力来源）
- `shots/07-probe-dialog-fixed.png` — 文案换行修复前的对照
