# 本机 GPU 转录 Agent 接入指南

把 whisper 转录从平台所在的 NAS/服务器挪到装有 NVIDIA 显卡的本机或工作站，同时保证转录只吃空闲 GPU：其他服务要用显卡时自动让出。Linux 与 Windows 都可以运行，macOS 不支持（没有 NVIDIA/CUDA，使用平台内置转录即可）。

## 工作方式

- **平台侧**：`transcribe_executor` 切到 `external` 后，平台 worker 不再领取 `transcribe` 任务，只把任务留在队列里；状态页和恢复开关都在「系统设置 → GPU 转录」。切回 `internal` 后 worker 会重新领取队列里的转录任务。
- **GPU Agent**：一个常驻/定时拉起的 Python 进程，不加载模型；只有真正要转录时才启动子进程加载 faster-whisper，任务结束或让出后子进程退出、显存释放。
- **认领与租约**：Agent 调 `/api/agent/transcribe/claim` 认领排队任务，任务进入 running 并带上租约；转录中定期心跳续租；结果回传 `/report` 后由平台复用内置转录落库逻辑（字幕、素材状态、步骤、事件、重试额度与内置 worker 完全一致）。租约过期由平台 janitor 自动回收。
- **最低优先级、空闲才工作、随时让出**：
  - 认领前用 `nvidia-smi` 看目标 GPU：有其他计算进程或空闲显存低于 `XSAI_GPU_MIN_FREE_MB` 时直接退出，等下次定时器拉起再看，不抢卡。
  - 转录中每隔 `XSAI_FOREIGN_CHECK_SECONDS`（默认 2 秒）复查；一旦发现不属于自己的 GPU 计算进程，立刻终止转录子进程，调 `/release` 把任务放回队列（退还本次尝试额度），然后退出。
  - 收到 SIGTERM/SIGINT/SIGBREAK（Linux systemd 停服、配合高优先级服务启动前让位）时同样秒级终止子进程、释放任务再退出。
  - 配合 `local-llm` 时，`scripts/gpu-yield.sh` 的 `GPU_SERVICES` 与 `runtime/gateway.py` 的 `EXTERNAL_GPU_SERVICES` 已包含 `platform-transcribe-agent.service`，高优先级 GPU 服务启动前会先停掉本 Agent。

## 平台侧配置（用户入口）

1. 打开 **系统设置 → GPU 转录 → 谁来做转录**，选择「本机 GPU Agent」并保存。保存写入 `system_setting['transcribe_executor']`，**立即生效、无需重启**；它优先于部署环境变量 `PLATFORM_TRANSCRIBE_EXECUTOR`（只读展示环境变量默认值）。
2. 打开 **AI 接入**（`/ai`），创建一个 API Key，勾选 **`read` 与 `operate`** 权限。明文只在创建时显示一次，把它写入本机 Agent 配置文件，不要提交到仓库或粘贴到聊天/日志。
3. 存量素材补录：同一页的「执行器状态」会显示队列中、运行中（外部/平台拆分）、待转录素材与可补录入队数量。点 **补录入队** 可把「视频、已下载完成、`transcribe_status=pending` 且还没有排队/运行中转录步骤」的素材补进队列，单次上限 2000，可重复点击且不会重复入队。`download_status=error` 或非视频素材不会入队，会留在待转录计数里。
4. 回退：把执行方式切回「平台自己跑」即可。切换不影响已经由外部租约持有的进行中任务；若急需平台接手，可在 Agent 侧停止并等待租约到期（默认 300 秒）或租约回收后再由 worker 领取。

状态接口也可用管理员登录会话直接查询：

- `GET /api/system/transcribe-settings` / `PUT /api/system/transcribe-settings`（body `{"executor": "internal"|"external"}`）
- `GET /api/system/transcribe-agent/status`
- `POST /api/system/transcribe-agent/enqueue-pending`（body 可选 `{"limit": 500}`，范围 1~2000）

外部 Agent 使用的接口（API Key，`read` 可查询、`operate` 可认领/回传/补录）：

| 方法 | 路径 | 作用 |
|------|------|------|
| GET | `/api/agent/transcribe/status` | 队列与执行器概况 |
| POST | `/api/agent/transcribe/claim` | 认领一条 queued 转录任务并拿租约 |
| POST | `/api/agent/transcribe/{job_id}/heartbeat` | 续租 |
| POST | `/api/agent/transcribe/{job_id}/report` | 回传转录结果（契约校验，坏数据 422 且保留租约） |
| POST | `/api/agent/transcribe/{job_id}/fail` | 上报失败（可重试/不可重试） |
| POST | `/api/agent/transcribe/{job_id}/release` | 让出/停服时释放任务回队列并退还尝试额度 |
| POST | `/api/agent/transcribe/enqueue-pending` | 补录存量 pending 素材 |

## 本机环境要求

- 一张 NVIDIA 显卡与正常工作的驱动，`nvidia-smi` 在 PATH 中（`nvidia-smi -L` 能看到卡）。
- Python 3.11+，`ffmpeg` 在 PATH 中。
- 仓库代码与依赖。在仓库根目录执行：

  ```bash
  python -m venv .venv
  # Linux
  .venv/bin/pip install -e ".[transcribe]"
  # Windows
  .venv\Scripts\pip.exe install -e ".[transcribe]"
  ```

- 模型：默认 `medium / cuda / float16`。首次联网可自动下载；离线机器把模型放到 `PLATFORM_WHISPER_MODEL_DIR` 指向的 Hugging Face 缓存根目录（其下是 `models--Systran--faster-whisper-medium/snapshots/...`），脚本默认 `HF_HUB_OFFLINE=1`，找不到模型会报错退出。
- 建议预留空闲显存 ≥ 4000 MiB（可通过 `XSAI_GPU_MIN_FREE_MB` 调整）；medium float16 实测峰值约 2.2–2.8GB。

## 配置文件与环境变量

所有平台通用一份配置文件：

- Linux：`~/.config/platform-transcribe-agent/env`
- Windows：`%USERPROFILE%/.config/platform-transcribe-agent/env`
- 任意平台可用环境变量 `XSAI_ENV_FILE=/path/to/env` 指定其他路径。
- 文件格式为 `KEY=VALUE`，支持 `#` 注释、`export KEY=VALUE`、成对引号；**进程环境变量优先于文件**（systemd `EnvironmentFile` 注入的值不会被覆盖）。
- 权限建议 600（Windows 限制为当前用户可读写）。模板见 `scripts/gpu-transcribe-agent.env.example`。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `XSAI_ENV_FILE` | 默认配置文件路径 | 配置文件位置 |
| `XSAI_API_BASE` | `http://127.0.0.1:9100` | 平台地址；本机连 NAS 时填 NAS 局域网地址，如 `http://192.168.2.4:9100` |
| `XSAI_API_KEY` | 必填 | AI 接入创建的 API Key，至少 `read` + `operate` |
| `XSAI_AGENT_NAME` | `local-gpu-agent` | 日志与任务租约里的 Agent 标识，多台机器取不同名字 |
| `XSAI_GPU_INDEX` | `auto` | `auto` 自动挑可用卡；也可写 `0`/`1` 等固定序号 |
| `XSAI_GPU_MIN_FREE_MB` | `4000` | 认领前要求的最小空闲显存（MiB） |
| `XSAI_LEASE_SECONDS` | `300` | 认领租约长度（秒），服务端会钳制到允许范围 |
| `XSAI_HEARTBEAT_SECONDS` | `0` | 覆盖服务端建议心跳间隔；0 表示使用服务端下发值 |
| `XSAI_FOREIGN_CHECK_SECONDS` | `2` | 转录中复查外来 GPU 占用的间隔（秒） |
| `XSAI_PATH_MAP` | 空 | `平台容器路径前缀=本机路径前缀`，多条用 `;` 分隔，最长前缀优先 |
| `XSAI_TMP_DIR` | `~/.cache/xsai-transcribe-agent/tmp` | 映射不到时签名下载的临时目录，用完即删 |
| `XSAI_MAX_JOBS` | `0` | 处理 N 条后退出（调试用）；0 不限 |
| `PLATFORM_WHISPER_MODEL` | `medium` | faster-whisper 模型名或路径 |
| `PLATFORM_WHISPER_DEVICE` | `cuda` | 推理设备 |
| `PLATFORM_WHISPER_COMPUTE_TYPE` | `float16` | 计算精度 |
| `PLATFORM_WHISPER_LOAD_TIMEOUT_SECONDS` | `120` | 子进程加载模型超时 |
| `PLATFORM_WHISPER_MODEL_DIR` | 空 | 模型缓存根目录（Hugging Face hub 目录） |
| `HF_HUB_OFFLINE` | `1` | 是否只读本地模型缓存；需联网下载时设为 `0` |

### 路径映射 `XSAI_PATH_MAP`

Agent 认领任务时拿到平台看到的素材路径（NAS 容器内路径）。配了映射且本机路径存在，就直接读盘，不走 HTTP 下载；映射不到或文件不存在时自动回退到平台签名下载接口，所以映射是可选的，但大文件直接挂载读盘更快。

多条映射用分号分隔，最长前缀优先：

```bash
# Linux：NAS 原目录挂载到本机
XSAI_PATH_MAP=/mnt/douyin-archive=/mnt/nas-sucai/星算运营库/04_素材资产库/原始素材/抖音案例库

# Windows：路径用正斜杠，避免转义问题
XSAI_PATH_MAP=/mnt/douyin-archive=D:/素材库/抖音案例库
```

多个发布目录时用 `;` 连接：`/mnt/douyin-archive=D:/素材库/抖音案例库;/mnt/bili-archive=D:/素材库/B站案例库`。

## Linux 配置

1. 按上文准备 `.venv` 与配置文件 `~/.config/platform-transcribe-agent/env`，先 `chmod 600`，目录 `chmod 700`。
2. 手动试跑一次：

   ```bash
   cd /path/to/platform-api
   .venv/bin/python scripts/gpu_transcribe_agent.py
   ```

   队列为空、GPU 被占用或成功后脚本都会退出，这是设计行为（靠定时器再次拉起）；看输出确认能连上平台且没有 `XSAI_API_KEY` / GPU 相关报错。

3. systemd 用户服务与定时器（示例，路径按实际修改）：

   `~/.config/systemd/user/platform-transcribe-agent.service`

   ```ini
   [Unit]
   Description=星算素材库 · 本机 GPU 转录 Agent（最低优先级，空闲才占卡）
   After=network-online.target
   StartLimitIntervalSec=0

   [Service]
   Type=simple
   WorkingDirectory=/path/to/platform-api
   EnvironmentFile=%h/.config/platform-transcribe-agent/env
   Environment=PYTHONUNBUFFERED=1
   ExecStart=/path/to/platform-api/.venv/bin/python scripts/gpu_transcribe_agent.py
   KillMode=mixed
   TimeoutStopSec=30
   Restart=on-failure
   RestartSec=30
   Nice=10

   [Install]
   WantedBy=default.target
   ```

   `~/.config/systemd/user/platform-transcribe-agent.timer`

   ```ini
   [Unit]
   Description=定时拉起本机 GPU 转录 Agent（忙时让出，空闲自动续跑）

   [Timer]
   Unit=platform-transcribe-agent.service
   OnBootSec=30s
   OnUnitInactiveSec=60s
   AccuracySec=5s

   [Install]
   WantedBy=timers.target
   ```

   启用：

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now platform-transcribe-agent.timer
   loginctl enable-linger "$USER"   # 未登录桌面时也能随系统启动
   systemctl --user status platform-transcribe-agent.timer
   journalctl --user -u platform-transcribe-agent.service -f
   ```

   定时器每 60 秒检查一次：转录完队列或让出后服务正常退出，下一次触发再拉起。`systemctl --user stop platform-transcribe-agent.service` 会发 SIGTERM，Agent 终止子进程并释放任务后再退出；之后定时器可能会再次拉起，需要长时间停用请同时 `disable --now platform-transcribe-agent.timer`。

4. 与 `local-llm` 联动让位（如本机装了它）：确认 `local-llm/scripts/gpu-yield.sh` 的 `GPU_SERVICES` 与 `runtime/gateway.py` 的 `EXTERNAL_GPU_SERVICES` 含 `platform-transcribe-agent.service`。高优先级 GPU 服务启动前会先停本服务；即使没接入这套脚本，Agent 自身也会在检测到外来 GPU 进程约 2 秒内让出。

## Windows 配置

1. 安装 NVIDIA 驱动（确认 `nvidia-smi` 可用）、Python 3.11+、ffmpeg，并把 ffmpeg 加入 PATH。
2. 在仓库目录建虚拟环境并安装依赖：

   ```powershell
   cd D:\repos\platform-api
   py -3.11 -m venv .venv
   .\.venv\Scripts\pip.exe install -e ".[transcribe]"
   ```

3. 建立配置文件 `%USERPROFILE%\.config\platform-transcribe-agent\env`（注意前面有个点），例如：

   ```ini
   XSAI_API_BASE=http://192.168.2.4:9100
   XSAI_API_KEY=replace-with-api-key
   XSAI_AGENT_NAME=my-windows-gpu
   XSAI_GPU_INDEX=auto
   XSAI_GPU_MIN_FREE_MB=4000
   XSAI_PATH_MAP=/mnt/douyin-archive=D:/素材库/抖音案例库
   PLATFORM_WHISPER_MODEL_DIR=C:/Users/you/.cache/huggingface/hub
   ```

   可用 PowerShell 收紧权限（只允许当前用户访问）：

   ```powershell
   $envFile = "$env:USERPROFILE\.config\platform-transcribe-agent\env"
   icacls $envFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)"
   ```

4. 手动试跑：

   ```powershell
   cd D:\repos\platform-api
   .\.venv\Scripts\python.exe scripts\gpu_transcribe_agent.py
   ```

5. 用 **任务计划程序（Task Scheduler）** 常驻：
   - 创建任务，触发器选「登录时」并勾选「重复任务间隔：1 分钟」（持续无限期，这样 Agent 因 GPU 忙退出后每分钟会再检查一次）。
   - 操作：程序 `D:\repos\platform-api\.venv\Scripts\python.exe`，参数 `scripts\gpu_transcribe_agent.py`，起始于 `D:\repos\platform-api`。
   - 设置里勾选「如果任务已在运行，则不再启动新实例」；建议只在用户登录时运行，这样能使用该用户目录下的 `.venv` 与模型缓存。
   - 停止任务时任务计划程序可能直接结束进程；已认领任务会在租约到期后被平台回收（默认 300 秒），也可把租约调短。
   - Windows 没有 systemd 联动，Agent 靠 `nvidia-smi` 每 2 秒复查外来进程自动让出；若希望更高优先级服务一启动就让出，可在该服务启动脚本里先 `schtasks /End /TN "任务名"` 再启动。

## 故障排查

- **日志里说缺少 `XSAI_API_KEY`**：检查配置文件路径与文件名（Windows 是 `.config` 带点）、是否写了 `XSAI_ENV_FILE`，以及文件里键名拼写。
- **认领返回 409**：平台执行方式还是 `internal`。到「系统设置 → GPU 转录」保存为「本机 GPU Agent」，或检查环境变量 `PLATFORM_TRANSCRIBE_EXECUTOR`；设置页的值优先。
- **`读取 GPU 状态失败` / `没有探测到 GPU`**：`nvidia-smi` 不在 PATH 或驱动异常；在运行 Agent 的同一终端/服务环境里执行 `nvidia-smi -L` 验证。
- **一直不认领并退出（GPU 被占用/显存不够）**：先把手动占卡的进程停掉，或调低 `XSAI_GPU_MIN_FREE_MB`（但需大于模型峰值，medium float16 约 2.2–2.8GB），或用 `XSAI_GPU_INDEX` 指定另一张空闲卡。
- **模型加载失败 / 离线报找不到模型**：检查 `PLATFORM_WHISPER_MODEL_DIR` 指向 Hugging Face hub 根目录，且下面有 `models--Systran--faster-whisper-medium`；需要临时联网下载时设 `HF_HUB_OFFLINE=0`。
- **回传 422**：平台对结果契约做了校验，租约会保留，Agent 会调 `/fail` 上报错误；看 Agent 日志里的错误原因。
- **平台状态里看不到运行中的外部任务**：确认平台设置页已保存为 external，且任务确实由带 `operate` 权限的 Key 认领；在「系统设置 → GPU 转录」看「外部/平台」拆分计数。
- **路径映射没生效**：映射左边是平台容器里的完整前缀（如 `/mnt/douyin-archive`），右边是本机真实可读目录；Windows 用正斜杠；多条用 `;` 分隔。没匹配上会走签名下载，功能仍可用但更慢。

## 安全注意事项

- API Key 明文只放在本机配置文件里，不要提交到 git、贴到日志或聊天；怀疑泄露时在「AI 接入」吊销并新建，更新配置后重启 Agent。
- 配置文件权限保持 600（Windows 仅当前用户访问）；仓库里的 `.example` 文件不含真实 Key。
- Agent 只通过 HTTP 调平台接口，不会执行平台下发的命令；跨网络使用时建议走内网/VPN 或 HTTPS 反向代理，不要直接暴露平台到公网。
- 让出时会调用平台 `/release` 退还尝试额度，任务回队列，不会丢失素材。
