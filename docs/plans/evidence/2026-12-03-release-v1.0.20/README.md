# v1.0.20 发布 — NAS 升级与复验

版本：`v1.0.20`　镜像：`ghcr.io/ly1713/platform-api:v1.0.20`（digest `sha256:28426f1b…`）
边车：`ghcr.io/ly1713/platform-api-updater:v1.0.20`（digest `sha256:60cc8b79…`）
Release：https://github.com/ly1713/platform-api/releases/tag/v1.0.20
修复内容见 `../2026-12-03-stale-probe-yields/result.md`。

## 升级前（`preflight.md`）

NAS 跑 `v1.0.19`。库里 127 条能力 **100% 是 `probe/v2`**，`probe_status` = failed 22 / partial 10 / passed 12。
能力表一条也没用上 —— 这就是 v1.0.19 修复在 NAS 上无效的证据。

## 升级

真浏览器走「版本与升级 → 发现新版本 v1.0.20 → 升级」，preflight 截图见
`02-version-before.png` / `03-check-update.png` / `04-upgrade-progress.png`。

升级后：

```json
{"app_version":"v1.0.20","git_commit":"3a558b3c54bd28878acffa4dbfc27fd5719ed101",
 "version_source":"release_image","db_revision":"0036","db_head":"0036","db_in_sync":true}
```

`PLATFORM_VERSION` 已钉到 `v1.0.20`。

## 复验：修复真的生效了

接口读回（`after-check.txt`，44 个模型）：

```
模型数: 44
probe_status: {'catalogued': 44}
text source: {'catalog': 44}
probe_error 非空数: 0
replaced_probe 条数: 125
```

关键型号：

```
claude-fable-5-2        status=catalogued  text=True src=catalog  img=True  vid=None
claude-sonnet-5-5       status=catalogued  text=True src=catalog  img=True  vid=None
kimi-k3                 status=catalogued  text=True src=catalog  img=True  vid=True
qwen3.8-27b-uncensored  status=catalogued  text=True src=catalog  img=True  vid=None
glm-5.3                 status=catalogued  text=True src=catalog  img=None  vid=None
```

### 关键指标：没有一条能力被降级

对着升级前的快照逐项比：

```
能力项总数 127
由不能 -> 能: 35
保持不变     : 92
由能 -> 不能 : 0        ← 护栏起作用了
```

其中 `qwen3.8-27b-uncensored`.image 保持 True：旧实测证明过它能看图，能力表没声明，
按设计不采信目录的否定（否则就是把用户能用的能力改小）。

### 浏览器实景

真鼠标键盘登录后点侧栏「模型接入」：

```
「已对照能力表」: 44      ← 44 行全部
「检测失败」: 0
「不可用」: 0
console_errors: 0   page_errors: 0   api_5xx: 0
```

徽章提示如实说明来源，例如：

> 旧版实测结论已作废（探针本身判错了），当前依据：内置能力表：文字、看图；不支持自定义 temperature
>
> 旧版实测结论已作废（探针本身判错了），当前依据：向量模型，不做对话

截图：`03-model-access.png`

## 数据回归

| 表 | 升级前 | 升级后 |
|---|---|---|
| platform_account | 2 | 2 |
| content_item | 9399 | 9399 |
| media_asset | 9266 | 9266 |
| creator_profile | 749 | 749 |
| sync_run | 660 | 660 |
| job_queue | 1281 | 1281 |
| ai_provider | 2 | 2 |
| ai_model | 44 | 44 |

零损失。

## 说明两点

1. **数据库里仍是 `probe/v2`（127 条）** —— 这是对的。`capabilities_of()` 是**读取时**
   判定过期并由能力表接管，不回写库。好处是旧结论原样留着，能力表漏报时可以回退；
   代价是直接看库看不出升级效果，得看接口/页面（本文件记录的就是接口结果）。
2. **`PLATFORM_UPDATER_VERSION` 仍停在 v1.0.18** —— 边车按设计不随升级重建
   （见 `docker-compose.yml` 注释：主镜像推了新版本而边车没推时，跟随默认值会让边车
   `manifest unknown` 起不来，一键升级入口直接消失）。它没挡住这次升级，不列为阻塞项。
