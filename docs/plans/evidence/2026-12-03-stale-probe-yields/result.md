# v1.0.20 过期实测让位给能力表 — 验收记录

日期：2026-12-03
版本：v1.0.20（commit `f022b1e`，merge `3a558b3`）
起因：v1.0.19 发布到 NAS 后复验发现本轮能力表修复**在 NAS 上等于没生效**。

## 一、问题是什么

v1.0.18 的探针有两个硬伤：

1. 视频用 `{"type": "video_url"}` 发送 —— 这个内容类型在 OpenAI chat 协议里不存在，
   网关静默丢弃，模型收到的是「没有视频」，于是 44 个模型的视频项**全被判 false**。
2. 无条件塞 `temperature: 0` —— 不接受自定义 temperature 的型号直接回 400，
   被记成「模型不能用」。

v1.0.19 引入了开源能力表（models.dev），但没动存量结论。`capabilities_of()` 里
「实测优先于能力表」的规则让 44 个模型上带着 `source=probe` + `probe_version=v2` 的
旧结论继续生效 —— 能力表被压在下面，看不见。

## 二、怎么改的

1. `model_probe._PROBE_VERSION` v2 → v3，v2 的结论一律视为过期。
2. `model_access_service._catalog_fallback()`：过期结论先问能力表，能力表有依据就用它顶上，
   不再把「探针自己判错了」显示成「这个模型不能用」。
3. 两条护栏，防止修复本身造成倒退：
   - **能力表里没有的私有型号**保留原结论（否则升级会把只能靠实测的私有型号一起打死）。
   - **旧实测证明过 capable 的能力**（`value=True`）不被能力表的否定降级，只标 `stale` 待重测
     （实测 `qwen3.8-27b-uncensored` 能看图，目录未声明 image）。
4. `probe_status` 新增 `catalogued`，`probe_error` 在能力被接管后清空 —— 那条报错描述的是
   探针的毛病，不是模型的。
5. 修掉 `legacy_llm_migration` 每次启动把 catalog 结论改写成占位符的问题（`_KEEP_SOURCES`）。

## 三、离线验证（对着 NAS 真实的 44 条 capabilities）

19/44 条结论被纠正，**0 条能力被降级**；`qwen3.8-27b-uncensored`.image 与 `glm-5.3`.json 保留。

## 四、端到端验证（隔离实例模拟存量升级）

方法：起一个干净实例（端口 9191），把 NAS 上 44 条真实 `capabilities` 记录连
`probe_status='failed'` / `probe_error="Client error '400 Bad Request'"` 一起注入，
再读接口。

```
probe_status: {'catalogued': 44}
text source: {'catalog': 44}
probe_error 非空数: 0

claude-fable-5-2           status=catalogued   text=True src=catalog   img=True vid=None
claude-sonnet-5-5          status=catalogued   text=True src=catalog   img=True vid=None
kimi-k3                    status=catalogued   text=True src=catalog   img=True vid=True
qwen3.8-27b-uncensored     status=catalogued   text=True src=catalog   img=True vid=None
glm-5.3                    status=catalogued   text=True src=catalog   img=None vid=None
```

浏览器实景（Playwright 真事件）：44 行全部显示「已对照能力表」，徽章提示为
「旧版实测结论已作废（探针本身判错了），当前依据：内置能力表：…」，控制台零报错。

截图：`shots/table.png`

## 五、测试

- 后端全量：**1558 passed, 2 skipped**
- `npm run check` 通过；`npm run build:release` 成功
- 新增回归测试：
  - `test_outdated_probe_yields_to_catalog_instead_of_all_broken`
  - `test_private_model_with_old_probe_is_not_broken_by_upgrade`
  - `test_outdated_probe_that_proved_capable_is_not_downgraded`
  - `test_unknown_kind_is_untested_not_failed`
  - `test_login_reports_real_assignment_state`
  - `test_legacy_repair_never_overwrites_catalog_capabilities`

## 六、NAS 复验

见 `../2026-12-03-release-v1.0.20/`。
