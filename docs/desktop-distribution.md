# 桌面版分发（Windows / macOS 绿色包）

面向最终用户的分发形态是**本地后端 + 系统浏览器**，不是桌面壳应用：

- 用户下载压缩包，解压到任意目录；
- 双击 `start.bat`（Windows）或 `start.command`（macOS）；
- 程序内置 Python 运行时启动本地后端（`127.0.0.1`），并自动打开系统默认浏览器；
- 关闭启动器窗口即退出。

数据架构是**纯本地 SQLite**，数据存在系统的用户数据目录，不在程序目录里。

---

## 1. 进程模型

```
start.bat / start.command
  └─ app.desktop            ← 启动器（建目录、建密钥、跑迁移、拉子进程、开浏览器）
       ├─ app.main          ← API（uvicorn，只监听 127.0.0.1）
       └─ app.workers.runner ← worker（下载/转录/探测等重活）
```

**为什么是两个进程而不是一个进程两个线程**：worker 里的下载/转录是重活，
历史上一条卡住的任务会拖垮整个进程。分开后 API 始终能响应（用户至少看得到
"任务在跑"），worker 崩了也只影响任务推进。容器部署早就是这个结构，桌面版
沿用可共享同一套已验证的并发语义（见 `app/db.py` 顶部关于 SQLite 加固的说明）。

**为什么只绑 `127.0.0.1`**：桌面版没有账号体系（单机单用户）。绑 `0.0.0.0`
等于把用户的抖音 Cookie、素材库和本机文件暴露给同一局域网内的任何人。

---

## 2. 启动顺序（不可调换）

`app/desktop.py:start_desktop()` 严格按此顺序执行：

1. **确定数据目录**（`bootstrap_data_dir()`，必须在任何 `app.config` 导入之前）
   `settings` 是模块级单例，一旦导入就定型，之后再改环境变量无效。
2. **生成 `secret.key`**（`ensure_secret_key()`）
   迁移 `0018_model_access` 要求加密子系统已就绪，且它走 `key_is_configured()`
   （**不**触发自动生成，防止覆盖已有凭证的解密能力）。少了这一步，首次启动会
   直接报"模型接入迁移需要 PLATFORM_CREDENTIAL_ENC_KEY"。
3. **`alembic upgrade head`**（仅在库不存在或版本落后时）
   首次建库即全量 schema；用户升级到含新迁移的新版本时，这条路径顺带把库升上去。
   比 `create_all` 更值，因为升级路径免费拿到。
4. **起 API，等健康检查通过**（`wait_for_health()`）
   不等就开浏览器，用户会看到 `ERR_CONNECTION_REFUSED` 并以为程序坏了。
5. **起 worker**。
6. **开浏览器**。

---

## 3. 数据位置

| 平台 | 数据目录 |
|------|----------|
| Windows | `%LOCALAPPDATA%\XingCai` |
| macOS | `~/Library/Application Support/XingCai` |
| Linux | `~/.local/share/XingCai` |

目录里有：`platform.db`（SQLite）、`secret.key`（凭证加密密钥）、`logs/`
（`api.log` / `worker.log`）、`startup-error.log`（启动失败时）。

**为什么不用程序目录**：安装目录可能只读（macOS `.app`、`Program Files`），
Windows 上还会被 UAC 虚拟化悄悄重定向到 VirtualStore，表现为"数据莫名消失"。

> 注意：`app/config.py` 的 `_default_data_dir()` 只在 PyInstaller（`sys.frozen`）
> 下走用户目录；绿色包用的是**内置的真实解释器**，`sys.frozen` 为 False，所以
> 数据目录由**启动器显式设置 `PLATFORM_DATA_DIR`**。判据刻意不用"前端产物是否
> 存在"——开发机跑过 `npm run build:release` 之后 `app/static/index.html` 也存在，
> 用它判断会让开发机的数据目录悄悄搬家。

---

## 4. 依赖策略

- **内置**：Python 运行时 + `pyproject.toml` 的核心依赖（fastapi/uvicorn/sqlalchemy/
  alembic/cryptography/apscheduler/yt-dlp…）。
- **不含**（首发）：语音转写栈（`faster-whisper` / `ctranslate2`）。

### 转写缺席时必须给说明（产品硬要求）

首发不含转写，但用户点「转录」时**绝对不能有交互黑洞**。实现分两层：

1. **后端如实报告**：`GET /api/system/capabilities`（公开只读）返回
   `available: false` + `detail`（缺什么）+ `fix`（运维向）+ `user_message`（用户向人话）。
2. **前端点击前拦截**：`web/src/pages/Assets.vue` 的 `ensureTranscribeReady()`
   在入队前查一次能力；缺失就弹 `ElMessageBox`（不是一闪而过的 toast），
   文案用 `user_message`，明确写"本机缺少语音识别引擎，因此暂时无法转录"
   以及"不影响下载、速览和爆款拆解"。

单个「转录」按钮与详情页「转录（普通）」共用同一个闸门，避免单条挡住、批量绕过。

`user_message` 与 `fix` 必须是两套文案：`fix` 写给运维（"按 uv.lock 安装"、
"容器镜像锁定版本"），`user_message` 写给桌面用户（不出现 lockfile/镜像/PATH）。

---

## 5. 打包

```bash
# 先构建前端（否则页面打不开）
cd web && npm run build:release

# 再打包
./scripts/build_desktop_bundle.sh --platform linux-x64
./scripts/build_desktop_bundle.sh --platform win-x64 --python /path/to/win/python
./scripts/build_desktop_bundle.sh --platform mac-arm64 --python /path/to/mac/python
```

产物：`dist/XingCai-<version>-<platform>.tar.gz`（Windows 为 `.zip`），约 250~300MB。

### 交叉打包

内置运行时必须是**目标平台**的可重定位解释器。Linux 上造不出 Windows 运行时，
所以交叉打包要用 `--python` 指一个该平台的可重定位解释器（推荐
[python-build-standalone](https://github.com/astral-sh/python-build-standalone)
产物）。脚本会校验 `sys.platform` 是否匹配目标平台。

### 三个必须守住的坑（都有回归测试）

1. **只能用 `sys.base_prefix`，不能用 `sys.prefix`。**
   宿主机若跑系统 Python，`sys.prefix` 就是 `/usr`，会把整个 `/usr/lib`
   （JVM、CUDA、固件…）打进包。**实测踩过：产出 7~12G。**
   脚本对 `base_prefix` 落在 `/usr`、`/opt/homebrew` 等系统目录时**直接拒绝**——
   因为 `.venv` 完全可能只是符号链接指向 `/usr/bin/python3`（本仓库的 `.venv` 就是）。

2. **绝不能删 `*.dist-info`。**
   里面有 `entry_points.txt`，APScheduler 等库靠它注册插件。删掉后运行期才报
   `LookupError: No trigger by the name "interval" was found`，后端起不来——
   源码运行永远复现不了，只有解压启动才会暴露。**实测踩过。**

3. **默认排除语音转写栈**（`EXCLUDE_TRANSCRIBE=1`）。
   打包机（开发者环境）通常装了 `.[transcribe]`，不排除就会被打进包，能力探测
   报 `available=true`、前端不显示说明，用户点了转写后本机开始下载模型、CPU 跑
   几分钟——与产品决定相反。需要时用 `--with-transcribe` 显式打开。

另有体积熔断：内置运行时超过 1536MB 直接失败，防止悄悄产出巨包。

### macOS 上独有、Linux 上永远复现不了的两个坑

4. **`settings` 必须在写库地址之后才定型。**
   `app/config.py` 末尾是 `settings = Settings()`，模块级单例；`app/db.py` 又在
   模块顶层 `make_engine(settings.resolved_database_url)`。桌面启动器若在写
   `PLATFORM_DATABASE_URL` 之前碰了 `app.config`（哪怕只是借 `portable_data_dir`
   这种纯路径函数），`settings` 就定型成**默认 PostgreSQL 地址**，桌面版随即
   `ModuleNotFoundError: No module named 'psycopg2'`——而它前面四个步骤全部打印
   “正常”，用户只看到「数据库初始化没有完成」。
   所以路径工具住在叶子模块 `app/core/paths.py`（不 import config），启动器
   在那里取目录 → 写环境 → 之后才允许导入 config。回归测试
   `tests/test_desktop_launcher.py::test_desktop_exports_sqlite_url_before_any_config_import`
   用 AST 钉住了这个顺序（文本匹配会被注释里满地的 "app.config" 误伤）。
   **2026-12-10 在 M1 真机解压双击实测复现并修好。**

5. **macOS 自带 bash 3.2，不支持“变量后面直接跟中文”。**
   `"解释器根目录：$PY_PREFIX（$(du -sh …)）"` 里的全角 `（` 会被吃进变量名，
   bash 3.2 当成 `$PY_PREFIX（` 这个不存在的变量，在 `set -u` 下直接
   `unbound variable` 让整个打包脚本退出。Linux 的 bash 5 对同写法宽容，所以
   只在 Mac 上炸。规矩：**中文标点紧跟在变量后面时一律写 `${VAR}`**。
   本次修了 5 个脚本共 15 处。

6. **`setsid` 是 util-linux 的命令，macOS 没有**（Homebrew 也不提供这个独立
   二进制）。`scripts/lib/local-install.sh` 曾无条件调用它，于是在 mac 上装完
   前四步全部“成功”，最后一步 `setsid: command not found`，API/worker 双双没
   起来。现在按 `command -v setsid` 退化到 `nohup`，且两条分支都保持 `$!` 就是
   uv 进程本身（不包 shell 函数，否则 pid 文件记成包装 shell，备份/升级停不掉
   旧实例，表现为“端口 9100 已被其他进程占用”）。

---

## 6. 信号与退出

- **SIGINT（Ctrl+C）**：Python 内建 `KeyboardInterrupt` 已能触发 `finally`。
- **SIGTERM**：Python 默认**立即终止**，`finally` 不跑 → 子进程成孤儿，继续占
  端口、继续下载。启动器用 `_install_terminate_handler()` 把它翻译成
  `KeyboardInterrupt`。**实测踩过**：修复前 SIGTERM 后 api/worker 全部残留。
- **worker 内部**：`app/workers/runner.py` 在 Windows 的 ProactorEventLoop 上
  `loop.add_signal_handler()` 会抛 `NotImplementedError`，已改为回落到
  `signal.signal()`；否则 worker 在 Windows 上关不掉。

停止时给 15 秒宽限（`_terminate(grace=15)`）：worker 收到信号后要等当前任务收尾。
直接 kill 会留下"卡在 running"的任务，下次启动要等 30 分钟才被 janitor 回收，
用户看到"有个任务永远转圈"。

---

## 7. 验收清单

打包后**必须**在目标系统上真机验证，不能只看"能解压"：

- [ ] 双击 `start.bat` / `start.command` 能起来，浏览器自动打开页面
- [ ] 数据目录生成在**用户目录**（不是程序目录）
- [ ] `GET /api/system/version` 返回 `db_in_sync: true`
- [ ] `GET /api/system/capabilities` 在首发包上返回 `available: false` 且有 `user_message`
- [ ] 点「转录」弹出醒目说明，不是静默入队、不是一闪而过的 toast
- [ ] 关闭启动器窗口后，`app.main` / `app.workers.runner` 进程确实退出
- [ ] 第二次启动跳过迁移（秒级），数据仍在

已知的平台差异（不是缺陷，是环境限制，需要在发行说明里讲清楚）：

- **语音转写只能跑 CPU**：`app/modules/transcription.py` 的 `_resolve_device()`
  只探测 CUDA，失败即回落 `cpu` + `int8`。Apple Silicon 的 Metal/MPS 与
  `ctranslate2` 的 CTranslate2 后端都不在支持范围，Mac 上转录比同价位 N 卡慢，
  且 `faster-whisper` 也没有 MPS 后端。要在 Mac 上快，只能换 `whisper.cpp` 之类
  的 Metal 引擎（未实现）。
- **Intel Mac 装不了转写栈**：`onnxruntime` 只有 `macosx_14_0_arm64` 轮子，没有
  x86_64 版本，`uv sync --extra transcribe` 在 Intel Mac 上直接解析失败。
  arm64（M 系列）不受影响。
- 下载来的绿色包带 quarantine 属性，首次打开会被 Gatekeeper 拦。发行时要给用户
  写明「右键 → 打开」或 `xattr -d com.apple.quarantine`，否则表现为“双击没反应”。

