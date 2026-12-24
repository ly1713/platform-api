import sys
from pathlib import Path

from pydantic import field_validator
from typing import Annotated

from pydantic_settings import BaseSettings, NoDecode
from sqlalchemy.engine import URL, make_url

# 数据目录的三个纯路径工具住在 app/core/paths.py（叶子模块，不 import config），
# 桌面启动器要在 Settings() 定型**之前**用它们，不能再从这里拿。这里 re-export
# 保持既有调用方（测试、脚本）的导入路径不变。
from app.core.paths import is_writable_dir, portable_data_dir, source_data_dir  # noqa: F401


def _default_data_dir() -> Path:
    """默认数据目录。

    绿色包由启动器（app/desktop.py）**显式**设置 PLATFORM_DATA_DIR，所以这里
    只兜底两种情形：容器/源码开发用仓库旁 data/，PyInstaller 单文件包用用户目录。

    判据刻意不用「前端产物是否存在」：开发机上跑过 `npm run build:release` 之后
    app/static/index.html 也会存在，用它判断会让开发机的数据目录悄悄搬到用户
    目录下——已有 Cookie 与素材"凭空消失"，是最难排查的一类问题。
    """
    if getattr(sys, "frozen", False):
        portable = portable_data_dir()
        if is_writable_dir(portable):
            return portable
        # 用户目录写不进去（企业策略/只读重定向盘等）：退回源码旁 data/。
        # 宁可位置不常规，也不能让程序起不来——启动器会把真实路径打印给用户。
        if is_writable_dir(source_data_dir()):
            return source_data_dir()
        return portable
    return source_data_dir()


class Settings(BaseSettings):
    """全局配置。环境变量前缀 PLATFORM_，例如 PLATFORM_PORT=9100。"""

    data_dir: Path = _default_data_dir()
    # 任务临时工作区根目录（压缩视频/切块/解码 PCM 等中间产物）。留空 = 系统临时目录
    # 下的 xsai-workbench（见 app/core/workspace.py）。任务结束整目录删除。
    workspace_dir: Path | None = None
    # 完整 DSN 是兼容入口（脚本/既有部署常用）。为空时由下面的结构化字段
    # 在进程内构建 URL，避免数据库密码里的 @ : / 等字符破坏连接串。
    database_url: str = ""
    db_host: str = "127.0.0.1"
    db_port: int = 5433
    db_user: str = "platform"
    db_password: str = "platform"
    db_name: str = "platform"
    # 启动时是否用 SQLAlchemy create_all 自动建表。开发默认 True；
    # 生产（compose）置 false，建表完全交给 Alembic（docker-entrypoint.sh）。
    auto_create_tables: bool = True
    # 启动版本门禁（契约 I3）：版本落后是否允许自动升级到 head；false 则拒绝启动，
    # 适合只读/演示实例（不擅自改库）。见 core/version_guard.py。
    auto_migrate: bool = True
    # 逃生开关：允许带"未知 revision"启动，仅供人工排障，正常部署保持 false。
    allow_unknown_db: bool = False
    # 一键升级（可选）：updater 边车地址，如 http://platform-updater:9200。
    # 留空 = 未启用（默认）；配置后前端「版本与升级」才显示升级按钮。
    updater_url: str = ""
    # 后端调 updater 的共享密钥（仅内网传递）；为空则拒绝调用。
    updater_token: str = ""
    # 检查更新用的 GitHub 仓库。
    update_repo: str = "ly1713/platform-api"
    # 可选 GitHub token：未认证 API 按出口 IP 每小时仅 60 次，多个实例共享
    # 同一 NAT 时很容易耗尽，导致版本页无法检查更新。只读公开仓库的 fine-grained
    # token（或无权限 PAT）即可；token 只随 Authorization 头发给 api.github.com。
    update_github_token: str = ""
    host: str = "0.0.0.0"
    port: int = 9100
    # 受信反向代理地址（逗号分隔 IP/CIDR，如 "127.0.0.1,172.16.0.0/12"）。
    # 只有对端地址落在这些网段内时，登录限流才采信 X-Forwarded-For / X-Real-IP；
    # 留空 = 永远使用 TCP 对端地址（客户端伪造转发头无效）。
    trusted_proxies: str = ""
    # 是否由后端托管前端构建产物（app/static）。
    # 开发默认 False：后端只提供 /api，前端走 Vite dev server(:5173)，
    #   避免"存在 app/static 就静默托管旧正式包"导致开发和正式包互相污染。
    # 生产（Docker）显式置 true。
    serve_frontend: bool = False
    # 凭证加密密钥来源（优先级见 core/crypto.py）：
    #   1) 环境变量 PLATFORM_CREDENTIAL_ENC_KEY（base64 的 32 字节）
    #   2) credential_key_file 指向的文件
    #   3) 都没有则在 data_dir/secret.key 生成（开发兜底）
    credential_enc_key: str = ""
    credential_key_file: Path | None = None
    # 账号定时体检间隔（分钟），0 表示关闭
    account_check_interval: int = 15
    # 订阅同步扫描间隔（分钟）：按 subscription.interval_minutes 到期即入队 sync。
    # 0 表示关闭（只保留手动同步）。
    subscription_scan_interval: int = 5
    # 扫码会话有效期（秒）。抖音扫码后常有"手机上二次确认"步骤，180s 偏紧，
    # 用户还没点确认就超时了，所以给到 5 分钟。
    qr_session_ttl: int = 300
    # 扫码用哪个浏览器引擎（抖音风控敏感，实测差异很大）：
    #   "auto"（默认）—— 有真实 Chrome 且能开图形界面时用它（有头），否则退回
    #                    Playwright 自带 Chromium（无头 + 指纹伪装）。
    #   "chrome"      —— 强制真实 Chrome（须已安装；无图形界面时会自动降级或报错）
    #   "chromium"    —— 强制 Playwright Chromium（NAS/容器等无桌面环境走这条）
    #
    # 背景（Mac 真机实测）：无头 Chromium 得靠 stealth 把 navigator.webdriver 抹成
    # false、伪造 plugins、并把 UA 谎称成 "Windows Chrome 126"——而真实环境是
    # macOS 无头，这组矛盾本身就是风控特征。真实 Chrome 有头模式天然
    # webdriver=false / plugins=5 / UA 与系统一致，抖音侧明显更顺。
    # NAS 是无桌面的 Docker 容器（只有 Xvfb、没有 Chrome），必须继续走 chromium。
    qr_browser_engine: str = "auto"
    # 真实 Chrome 的持久化用户目录（登录态/指纹留存在此，跨会话复用）。
    # 空 = data_dir/qr-chrome-profile。只有走 chrome 引擎时才用得到。
    qr_chrome_profile_dir: Path | None = None
    # worker 并发槽数。
    #
    # **已废弃**：2026-12-09 起任务按长/短分成两条独立计数的车道（见
    # ``worker_heavy_slots`` / ``worker_light_slots``），这个字段不再决定任何事。
    # 它只剩一个用途：让老的部署脚本（还写着 ``PLATFORM_WORKER_CONCURRENCY=4``）
    # 不至于突然失效——解析逻辑见 ``app/workers/runner.lane_slots``，只有在两条
    # 车道都没显式配置时才拿它按 1:2 比例分摊。新部署请不要配它。
    worker_concurrency: int | None = None
    # 长任务车道（转录 / 视频理解）的槽位数。默认 1：whisper 本来就只有
    # transcribe_parallel=1 个推理位（medium/int8 在 8 核上会吃满所有核，两个同时
    # 推理不是并行而是互相拖慢 + 内存翻倍，见 modules/transcription.py 的事故注释）。
    # 给 1 个槽就够了；给多了只是多几个槽一起等那把锁。
    worker_heavy_slots: int | None = None
    # 短任务车道（下载 / 采集 / 同步 / 评论 / 指标 / AI 分析…）的槽位数。
    # 与长任务**独立计数**：转录跑两小时不影响这里，采集照常领取。
    # 默认 3 而不是 2：这些任务平均十几秒到几十秒，槽位便宜，多给能明显减少排队。
    worker_light_slots: int | None = None
    # 同时进行的 whisper 推理数。与 worker 槽位分开配置：转录任务可以排队领在槽里，
    # 但真正的推理要串行，否则 8 核机器上两个 medium 模型互相拖慢、内存翻倍。
    transcribe_parallel: int = 1
    # 转录执行方式：
    #   internal = 本进程 worker 直接跑 faster-whisper（默认）；
    #   external = worker 不再领取 transcribe 任务，改由带 GPU 的外部 agent 通过
    #              /api/agent/transcribe/* 认领并回传（services/external_transcribe.py）。
    # NAS 上设为 external 可把转录从 NAS CPU 挪到本机 GPU。
    transcribe_executor: str = "internal"
    # 长音频按窗口切开转录（秒），以及窗口间重叠（秒）。
    # faster-whisper 内部会把整段音频的分块与 mel 特征全部驻留内存，与视频时长成正比：
    # 110 分钟音频约 1.26GB/任务（2026-12-08 NAS OOM 事故的根因）。切成窗口后，
    # 库内部那几份只与窗口长度相关，与视频总长脱钩。
    transcribe_window_seconds: int = 300
    transcribe_overlap_seconds: int = 5
    # 连续下载之间的最小间隔（秒）。抖音/CDN 对密集直链请求敏感，批量同步会一次入队
    # 几十条下载，必须拉开间隔（照抄抖小云在下载循环里的 Task.Delay）。
    # 保守档：抖小云是 random(1,4)s，我们取更慢的 4~10s，宁可慢也不触发风控。
    download_min_gap_seconds: float = 4.0
    # 间隔上浮的随机抖动上限（秒）；实际间隔 = gap + random(0, jitter)。
    download_jitter_seconds: float = 6.0
    # 平台出站 API 请求限速（按平台分桶的令牌桶）：每 60 秒最多放行多少次。
    # 参考 bili-sync 默认 4 次/250ms(≈16/s)，但那是单人少量场景；我们多账号批量同步，
    # 取明显更保守的 12 次/分钟（≈5 秒一次），避免 WAF/412/封号。
    rate_limit_per_minute: int = 12
    # --- 关键词搜索风控底座 -----------------------------------------------------
    # 搜索结果缓存时长（秒）：同平台同关键词同排序在 TTL 内直接回缓存，不再打上游。
    search_cache_ttl_seconds: int = 600
    # 空结果缓存更短：避免「确实没搜到」被缓存太久，又挡住短时间内的重复空搜。
    search_empty_cache_ttl_seconds: int = 120
    # 跨进程 single-flight 占位租约（秒）与等待别人搜完的最长时间（秒）。
    search_inflight_ttl_seconds: int = 120
    search_singleflight_wait_seconds: int = 30
    # 单次搜索最多返回多少条（限制隐藏的深翻页放大上游请求）。
    search_max_limit: int = 50
    # 共享搜索预算：每平台全局桶容量 / 每账号桶容量 / 每分钟补充数 / 最多等待秒数。
    search_budget_capacity: int = 2
    search_account_budget_capacity: int = 2
    search_rate_limit_per_minute: int = 6
    search_account_rate_limit_per_minute: int = 4
    search_budget_wait_seconds: int = 10
    # 单次搜索总超时（秒）：要短于 MCP 客户端默认 60s，避免客户端先超时、服务端还在等。
    search_timeout_seconds: int = 40
    # 风控 / 限流冷却时长（秒）：冷却期内直接拒绝或只回缓存，不换账号硬试。
    search_risk_cooldown_seconds: int = 2 * 3600
    search_rate_limit_cooldown_seconds: int = 30 * 60
    # 转录默认模型与设备（faster-whisper）
    # 出站代理（可选，默认关闭）：需要隔离出口 IP 时配置。
    # PLATFORM_OUTBOUND_PROXY 为全局代理；PLATFORM_PLATFORM_PROXIES 为按平台 JSON，
    # 例如 {"douyin": "http://user:pass@host:port", "bilibili": "none"}（none=强制直连）。
    outbound_proxy: str = ""
    # Compose always exports this key, even when the operator leaves it blank.
    # NoDecode lets the field validator below turn the empty string into the
    # documented "no overrides" default instead of failing inside json.loads().
    platform_proxies: Annotated[dict, NoDecode] = {}
    # 转录默认模型与设备（faster-whisper）
    # 默认 medium/int8：CPU 上同一条 48 秒口播，base 只认对 3/12 个专有名词，
    # medium 认对 11/12，耗时 47s → 100s。拆解的所有结论都建立在转录之上，
    # 名字听错的代价远大于多等一分钟。
    whisper_model: str = "medium"
    whisper_device: str = "auto"  # auto / cpu / cuda
    whisper_compute_type: str = "int8"
    # whisper 模型缓存目录；空 = data_dir/whisper-models。容器里 data_dir=/data 是
    # 持久卷，升级重建 worker 容器不会再丢模型、也不会每次重新下载
    # （2026-12-23 NAS 事故：HF 缓存随容器重建丢失，首次下载走 xet 无限挂起）。
    whisper_model_dir: str = ""
    # 模型加载（含首次下载）超时（秒）。超时后任务快速失败，不再让一条转录
    # 把 heavy 车道（默认 1 槽）无限占死。
    whisper_load_timeout_seconds: int = 600
    # 旧版 LLM 环境变量仅用于一次性认领（见 legacy_llm_migration）。新部署请在
    # 「模型接入」里配置 AiProvider；业务运行期不再读取这些值。
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    # 星算账号登录（模型接入页「用星算账号登录」）走的是站点 API，不是模型中转域名：
    # api.xsai5.xyz 只挂了 /v1/*，打 /api/* 会 404。部署到内网镜像/自建网关时改这里。
    xingsuan_site: str = "https://xsai5.xyz"
    # 关键词采集（P5）：单次抓取超时（各平台均为仓库内实现）
    crawl_timeout_seconds: int = 600

    # --- 模型能力：能力表优先，自动探测默认关闭 ---------------------------------
    # 导入/登录后是否**自动**逐条打上游探测能力。默认关闭：能力来自开源目录
    # （models.dev，见 app/services/model_catalog.py），探测既贵又慢，还会因为探测
    # 请求不合规（给不接受自定义 temperature 的模型塞 temperature=0、视频用不存在
    # 的 video_url 字段）把可用模型误判成不可用。用户在页面上点「重新检测」时
    # 始终会真的探测，不受这个开关影响。
    model_auto_probe: bool = False
    # 能力表远端地址与缓存时长（秒）。内置表覆盖本实例在用的型号，远端只做兜底。
    model_catalog_url: str = "https://models.dev/api.json"
    model_catalog_ttl_seconds: int = 12 * 3600

    # --- 远程 MCP 端点（局域网 / 反向代理）--------------------------------------
    # 是否在本服务上挂 `/mcp` 端点，让 Claude Code / Codex / 其他 MCP 客户端
    # **直接填 URL** 接入，不必在客户端机器上装 platform-api 源码。
    #
    # 默认关闭，理由：这个端点和 `/api/skills/*` 暴露同一批工具（含扫码登录、
    # 建采集任务、改 Cookie），一旦对外就多一个攻击面。默认开等于替所有既有部署
    # 改了安全姿态。要用的人显式打开，并清楚它在哪个网络里。
    mcp_remote_enabled: bool = False
    # 端点路径。默认 `/mcp`；反代已经占了同名路径时改这里。
    mcp_remote_path: str = "/mcp"
    # 允许的 Host 头（DNS rebinding 防护）。留空表示**只放行本机**，这在不改配置
    # 就打开时是最安全的默认；要局域网用必须显式写进来，例如
    # `192.168.2.4:9100,nas.local:9100`。支持 `host:*` 匹配任意端口。
    #
    # 为什么不默认放行全部：MCP 客户端的 Origin/Host 校验是这个端点唯一自带的
    # 反 DNS-rebinding 手段，放成 `*` 等于关掉它。用 `PLATFORM_MCP_ALLOWED_HOSTS=*`
    # 也支持，但从公网暴露时必须配 HTTPS 反代，见 docs/mcp-integration.md。
    mcp_allowed_hosts: str = ""
    # 是否允许远程调用 `operate` 类工具（扫码登录 / 建任务 / 改 Cookie）。
    # 默认关闭：远程端点只读，写操作仍要回本机 stdio 通道做。
    # 局域网内可信环境可以打开。
    mcp_remote_allow_operate: bool = False

    model_config = {"env_prefix": "PLATFORM_", "env_file": ".env"}

    @field_validator("workspace_dir", mode="before")
    @classmethod
    def _empty_workspace_dir_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("credential_key_file", mode="before")
    @classmethod
    def _empty_key_file_is_none(cls, value: object) -> object:
        # .env 里 PLATFORM_CREDENTIAL_KEY_FILE=（空值）会被解析成 Path('.')，
        # 进而在 crypto._load_key 触发 IsADirectoryError；统一按“未配置”处理。
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("platform_proxies", mode="before")
    @classmethod
    def _platform_proxies_json_or_empty(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return {}
        if isinstance(value, str):
            import json

            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("PLATFORM_PLATFORM_PROXIES 必须是 JSON 对象") from exc
            if not isinstance(parsed, dict):
                raise ValueError("PLATFORM_PLATFORM_PROXIES 必须是 JSON 对象")
            return parsed
        return value

    @property
    def resolved_database_url(self) -> str:
        explicit = (self.database_url or "").strip()
        if explicit:
            # An explicit DSN is an advanced escape hatch, not an invitation to
            # paste a raw password into a URL.  Fail at the configuration edge
            # with a fix that names the two supported options instead of
            # surfacing SQLAlchemy's ``invalid literal for int()`` later.
            try:
                make_url(explicit)
            except Exception as exc:  # noqa: BLE001 - normalize parser errors
                raise ValueError(
                    "PLATFORM_DATABASE_URL 不是有效 DSN；密码中的 @ : / 等字符必须 URL 编码，"
                    "或改用 PLATFORM_DB_HOST/PORT/USER/PASSWORD/NAME 结构化配置"
                ) from exc
            return explicit
        return URL.create(
            "postgresql+psycopg2",
            username=self.db_user,
            password=self.db_password,
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        ).render_as_string(hide_password=False)


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
