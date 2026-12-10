# macOS 部署可行性调查与三处平台缺陷 —— v1.0.35 验收

- 版本：v1.0.35（`git_commit=753a131`）
- 真机：**macOS 15.7.4 / arm64（M1）**，主机别名 `mac-ztb`
- 调查问题：「这个项目如果苹果用户想部署的话是否可行」
- 结论：**可行**。源码安装与绿色包两条路都在 M1 上真机跑通；Docker 路未在 Mac 上验证
  （机器没装 Docker，但镜像已发布 linux/arm64）。

---

## 一、这条记录修的是什么

三个缺陷有一个共同特征：**Linux 上永远复现不了**，所以源码运行、CI、NAS 全绿，
只有真的在 Mac 上解压双击才会暴露。三条都只在 macOS 上成立。

### 1. 绿色包启动即死：`No module named 'psycopg2'`

真机原始报错（`~/Library/Application Support/XingCai/startup-error.log`）：

```
星采工作台 启动失败：数据库初始化没有完成。

错误信息：No module named 'psycopg2'

数据目录：/Users/wang/Library/Application Support/XingCai
```

排查时用 import hook 在包里打出导入顺序，得到：

```
-- before bootstrap --
!! app.config imported; DB env=None
-- after bootstrap, env='sqlite:////Users/wang/Library/Application Support/XingCai/platform.db'
!! app.config imported; DB env='sqlite:////Users/wang/Library/Application Support/XingCai/platform.db'
RESOLVED: postgresql+psycopg2://platform:platform@127.0.0.1:5433/platform
```

读法：`PLATFORM_DATABASE_URL` 是在 bootstrap **之后**才写进环境的，而 `app.config`
已经在那之前被导入了（`bootstrap_data_dir()` 为了拿 `portable_data_dir` 而
`from app.config import ...`）。`settings` 是模块级单例，定型时环境里没有地址，
于是回落到默认 PostgreSQL；`app/db.py` 在模块顶层按它造 engine，直接
`ModuleNotFoundError: psycopg2` —— 而桌面版只用 SQLite，根本没装这个包。

**修法**：把 `portable_data_dir` / `source_data_dir` / `is_writable_dir` 下沉到叶子模块
`app/core/paths.py`（只依赖 os/sys/pathlib，不 import config），启动器在那里取目录 →
写环境 → 之后才允许导入 config。`app.config` 继续 re-export，既有调用方不变。

**回归测试**：
`tests/test_desktop_launcher.py::test_desktop_exports_sqlite_url_before_any_config_import`
用 AST 找「所有 `app.config` 导入」与「`_pin_sqlite_database_url` 调用」的行号并比较顺序。
**不用文本匹配**：注释和 docstring 里到处是 "app.config"，文本查找会被说明文字误伤
（第一版就是这么写错的，测试自己在正确代码上报红）。

### 2. 源码安装最后一步：`setsid: command not found`

macOS 上没有 `setsid`（util-linux 的东西，Homebrew 也没有这个独立二进制）。
`scripts/lib/local-install.sh` 无条件调用，于是前四步全部打印"成功"，最后一步
API 与 worker 都没起来，用户的 mac 上"装完了但网页打不开"。

**修法**：按 `command -v setsid` 退化到 `nohup`。两条分支都保持 `$!` 直接就是 uv 进程
本身——不能在 `&` 下包一层 shell 函数，那会多 fork 一个包装 shell，pid 文件记成包装
shell 的 pid，`restore-local.sh` / `upgrade.sh` 的 `local_stop` 判成"不是我们的进程"
而不杀，旧实例继续占 9100，新实例被端口检查拒绝。

> 这个坑是**修第一版时引入的**：最初把启动包进 `_detach()` 函数再 `&`，pid 记成了
> `bash ./scripts/install-local.sh`。恢复备份时现场复现：
> `!! 端口 9100 已被其他进程占用；为避免把旧服务误判为新实例，拒绝启动`。
> 去掉包装后 pid 文件正确指向 `uv run uvicorn app.main:app ...` / `uv run python -m app.workers.runner`。

### 3. 打包脚本：`PY_PREFIX（: unbound variable`

macOS 自带 bash 是 3.2（2007 年），会把中文全角括号「（」当成变量名的一部分。
`"解释器根目录：$PY_PREFIX（$(du -sh …)）"` 在 `set -u` 下直接判变量未定义、整脚本退出。
在 Mac 上直接验证过同型最小用例：

```
$ bash -c 'set -u; V=1; echo "$V（"'
bash: V: unbound variable
```

**修法**：5 个脚本共 15 处改成 `${VAR}`
（`build_desktop_bundle.sh` 12 处、`restore-local.sh`、`upgrade.sh`、`start.command`、
`local-install.sh`）。修完 `bash -n` 全绿，正则扫描 0 残留。

---

## 二、真机验收（M1 / macOS 15.7.4 / arm64）

### A. 绿色包

构建（在 Mac 上跑，产物是 mac-arm64）：

```
[build] 目标平台：mac-arm64    版本：0.1.0
[build] 解释器：Python 3.12 / darwin / arm64
[build] 解释器根目录：/private/tmp/macpy/python（ 66M）
[build] 已复制依赖：lib/python3.12/site-packages（244M）
297M	/tmp/bundletest/XingCai-0.1.0-mac-arm64
[build] 完成：/tmp/bundletest/XingCai-0.1.0-mac-arm64.tar.gz
[build] 体积： 96M
```

`./start.command` 启动（迁移从 0001 一路跑到 0039）：

```
INFO  [alembic.runtime.migration] Running upgrade 0038 -> 0039, model_assignment 记住「用户显式留空」

星采工作台 已启动：http://127.0.0.1:9100/
  日志目录：/Users/wang/Library/Application Support/XingCai/logs
  关闭本窗口即退出（会先停止正在跑的任务）。
```

版本与库状态：

```
{"app_version":"0.1.0-dev+unknown","git_commit":"unknown","build_time":"",
 "version_source":"source_checkout","db_revision":"0039","db_head":"0039","db_in_sync":true}
```

数据落到用户目录（不在程序目录），api 与 worker 两个进程都在：

```
drwxr-xr-x  logs
-rw-r--r--  platform.db        634880
-rw-r--r--  platform.db-shm     32768
-rw-------  secret.key            44

67148 .../python3 -m app.desktop
67206 .../python3 -m app.workers.runner
```

真浏览器（Playwright / headless Chromium）打开页面：

```
status 200
title 星采 Stargather · 素材管理加工
url   http://127.0.0.1:9100/#/login
console_errors []
```

截图已当场查看确认（1440×900 全页：登录页正常渲染，左侧品牌插画、右侧登录卡片都在），
但**未归档进仓库**——收工清场时连同 Mac 上的测试现场一并删除了。要复现需要重新在
Mac 上打一次包并启动，本次没有保留。

### B. 源码安装（`scripts/install-local.sh`）

同一台 M1 上另跑过一轮，逐项验过：

| 项 | 结果 |
|---|---|
| 安装 + 迁移 | 五步全过，库到 `0039`，`db_in_sync: true` |
| API + worker | 两个进程都起，pid 文件指向真进程 |
| 备份 / 恢复 | `backup-local.sh` → `restore-local.sh` 往返成功，数据一致 |
| `--service` | 注册 `com.stargather.platform-api` / `-worker` 两个 launchd 服务，`launchctl list` 可见 |
| 网页 | Playwright 真浏览器加载，HTTP 200、标题正确、console 0 error |
| 扫码引擎 | `_resolve_engine()` 选到 **chrome**（Mac 上有真 Chrome），不是 chromium |
| 语音转写 | `tiny` 模型 CPU int8 跑通 |
| psycopg2 | `--extra postgres` 装得上（桌面版不需要，但源码安装可选） |

### C. Docker

**没验证到**：这台 Mac 没装 Docker。镜像已发布 `linux/amd64` + `linux/arm64`，
Apple Silicon 上的 Docker Desktop 能跑 arm64 那份，但本次没有实机跑过。

---

## 三、写进文档的内容

- `README.md` 新增「方式 B+ · macOS 专用说明」：前置依赖、两种安装形态（源码 + 绿色包）、
  验收清单、**9 条报错 Q&A**（Gatekeeper/quarantine、psycopg2、setsid、bash 3.2 全角括号、
  端口占用、转录只能 CPU 且 Intel 无 onnxruntime 轮子、扫码需要真 Chrome + 图形会话、
  局域网访问、彻底卸载）。
- `docs/desktop-distribution.md` 新增「macOS 上独有、Linux 上永远复现不了的两个坑」，
  并补三条平台差异（Metal 不可用 / Intel 无轮子 / quarantine）。
- `v1.0.35` Release 正文同样包含安装步骤与 Q&A 表。

README 内部锚点用 GitHub 规则校验过，0 个失效链接。

---

## 四、没验到的部分（不许当已验）

- **Intel Mac 未上机**。`onnxruntime` 无 `macosx x86_64` 轮子是从依赖解析结果得出的
  （`uv sync --frozen --python-platform x86_64-apple-darwin` 报 "no wheel"），不是真机跑出来的。
- **Metal / MPS 加速未实现**。`app/modules/transcription.py::_resolve_device()` 只探测 CUDA，
  失败即 `cpu` + `int8`。Mac 上的转录速度未与任何基线对比过。
- **Gatekeeper 实机弹窗未复现**。quarantine 说明来自 macOS 的通用行为，不是本次截图证据；
  `xattr -dr` 命令本身在 Mac 上跑过（无输出即成功），但没有截图证明"去掉前打不开"。
- **Docker 路未在 Mac 上跑**（见上）。
- 绿色包只验了 **mac-arm64**；`mac-x64` 从未构建过。

## 五、NAS 升级与回归（v1.0.35）

已在 NAS 上升级并验收（项目硬规则：发布后必须在 NAS 上真机验证，不是"起来了"就算）。

升级与 pin：

```
PLATFORM_VERSION=v1.0.35 PLATFORM_UPDATER_VERSION=v1.0.35 docker compose --profile updater pull
PLATFORM_VERSION=v1.0.35 PLATFORM_UPDATER_VERSION=v1.0.35 docker compose --profile updater up -d

--- diff .env.bak-before-v1.0.35 .env ---
9c9
< PLATFORM_VERSION=v1.0.34
---
> PLATFORM_VERSION=v1.0.35
23c23
< PLATFORM_UPDATER_VERSION=v1.0.34
---
> PLATFORM_UPDATER_VERSION=v1.0.35
```

只改了这两行，其余配置一字未动。**没有新增数据库迁移**，`db_revision` 仍停在 `0039`。

版本与库状态：

```
{"app_version":"v1.0.35","git_commit":"753a13144ffda0a03ab4f7b63f3f3c555d3263b4",
 "build_time":"2026-12-10T14:55:55Z","version_source":"release_image",
 "db_revision":"0039","db_head":"0039","db_in_sync":true}
```

容器：

```
platform-api-platform-api-1        ghcr.io/ly1713/platform-api:v1.0.35          Up (healthy)
platform-api-platform-worker-1     ghcr.io/ly1713/platform-api:v1.0.35          Up
platform-api-platform-updater-1    ghcr.io/ly1713/platform-api-updater:v1.0.35  Up (healthy)
platform-api-db-1                  postgres:17-alpine                           Up (healthy)
```

回归（关键端点与 worker 车道都与升级前一致）：

```
/api/system/version -> 200    /api/system/capabilities -> 200
/api/health         -> 200    /                   -> 200

worker 启动，车道：长任务 1 槽（transcribe, understand_video），
短任务 3 槽（analyze, breakdown, crawl, delete_asset, download,
fetch_comments, probe_model, refresh_metrics, sync）

job_queue: dismissed=621  done=3021      （升级前后一致，无卡住任务）
alembic_version: 0039
```

真浏览器验收（升级后的 NAS，1440×900 与 390×844 两个视口）：

```
1440: status=200 title=星采 Stargather · 素材管理加工 overflow=false 密码框存在
 390: status=200 title=星采 Stargather · 素材管理加工 overflow=TRUE  密码框存在
console_errors=[]  page_errors=[]  api_5xx=[]
```

截图：`nas/1440-login.png`、`nas/390-login.png`，原始报告 `nas/browser.json`。

### 验收中发现的既有缺陷（**不是本次引入，未修**）

390px 视口横向溢出 12px（`scrollWidth 402 > innerWidth 390`）。定位到
`.login-card`：`width: min(400px, 100%)` + `padding: 32px 30px` + 2px 边框，
`box-sizing` 未含边框时实际宽 414px；窄屏媒体查询里写成 `min(420px, 100%)` 也没兜住。
截图里登录卡右侧被裁，输入框与按钮贴边。

**为什么判定是既有问题**：`git diff --stat v1.0.34..v1.0.35 -- web/ app/static/` 为空
——这一版前端一行没改，所以 v1.0.34 上同样溢出。本次不顺手改它，因为它属于登录页布局
调整（属于前端 UI 改动，需按项目规矩走 `frontend-design` 技能另行处理），混进一个
macOS 修复版本里会让变更难以回溯。**未验证**：这个缺陷在真机（非 headless）上是同样表现；
只在 headless Chromium 390px 下量过。

## 收工清场

Mac 上所有测试现场已删：

```
/tmp/bundletest、/tmp/xsai-mac-test、/tmp/xsai-dist、/tmp/macpy、
/tmp/mac-pystandalone.tar.gz、/tmp/xsai-mac-test-repo.tar.gz
~/Library/LaunchAgents/com.stargather.platform-api.plist
~/Library/LaunchAgents/com.stargather.platform-worker.plist
~/Library/Application Support/XingCai
```

复查 `ls -d /tmp/xsai* /tmp/bundle*`、`launchctl list | grep stargather`、
`pgrep -fl "app.desktop|workers.runner"` 均为空。
