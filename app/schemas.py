"""API 请求/响应模型。"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


# ---------- auth ----------
class AuthStatus(BaseModel):
    initialized: bool


class SetupRequest(BaseModel):
    password: str = Field(min_length=6, max_length=128)


class LoginRequest(BaseModel):
    password: str


class TokenResponse(BaseModel):
    token: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str = Field(min_length=6, max_length=128)


# ---------- accounts ----------
class PlatformInfo(BaseModel):
    platform: str
    label: str
    credential_kind: str
    supports_qr: bool
    credential_fields: list[dict]
    source_types: list[dict] = []
    download_qualities: list[dict] = []
    keyword_crawl: bool = False
    comments: bool = False
    follow_import: bool = False
    metrics: list[str] = []


class AccountOut(BaseModel):
    id: int
    platform: str
    platform_label: str = ""
    display_name: str
    external_id: str
    credential_kind: str
    status: str
    status_message: str
    last_checked_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    storage_root_id: int | None = None  # NULL = 使用默认根目录
    storage_root_name: str = ""  # 绑定的存储根名称（展示用）
    storage_root_path: str = ""  # 绑定的存储根路径（展示用）
    # 账号级同步总开关：False = 沉默期（禁止该账号所有同步/调用）。
    sync_enabled: bool = True
    credential_preview: dict[str, str] = {}  # 脱敏后的凭证字段

    model_config = {"from_attributes": True}


class AccountStorageUpdate(BaseModel):
    """给账号指定/清除存储根。storage_root_id=None 表示用默认根。"""

    storage_root_id: int | None = None


class AccountSyncToggle(BaseModel):
    """账号级同步总开关：False = 沉默期（禁止该账号所有同步/调用）。"""

    enabled: bool


class AccountCreate(BaseModel):
    platform: str
    display_name: str = ""
    credential: dict  # 明文字段，按平台 credential_fields 约定
    skip_check: bool = False  # True 时不立即探活（例如平台暂时风控）


class CredentialUpdate(BaseModel):
    credential: dict
    skip_check: bool = False


class CheckResponse(BaseModel):
    ok: bool
    status: str
    message: str


# ---------- QR login ----------
class QrLoginCreate(BaseModel):
    platform: str
    display_name: str = ""
    # 「重新扫码」：显式指定要覆盖的账号（扫码失败过的账号常没有 external_id，
    # 靠身份匹配会 409，用户就没法原地重试）。
    account_id: int | None = None


class QrLoginSession(BaseModel):
    session_id: str
    platform: str
    qr_image_base64: str
    expires_in: int
    # 屏幕上这张码**本身**的寿命（秒）。抖音单张码只活 ~59s 就会被登录页换新，
    # 与会话 TTL（expires_in，300s）不是一回事；前端倒计时应优先用它。
    qr_image_expires_in: int | None = None


class QrLoginStatus(BaseModel):
    # pending / scanned / confirmed / captcha（需电脑端人工过滑块）/ success / expired / error
    status: str
    message: str = ""
    account_id: int | None = None
    # 轮询遇到平台二维码自然过期时回传的新二维码（抖音约 60s 一换），前端直接换图继续。
    qr_image_base64: str | None = None
    # 随新图一起回传的"这张码还能活多久"，前端据此重置倒计时（抖音 ~59s）。
    qr_image_expires_in: int | None = None
    # 本次登录会话还剩多少秒（含 captcha 延后）；前端倒计时以此为准。
    expires_in: int | None = None

# ---------- Transport responses shared by the UI ----------
# These models intentionally describe the public JSON shape instead of ORM
# rows.  FastAPI derives the OpenAPI schema from them, and the TypeScript
# generator uses that schema so removing a field breaks `npm run check`.


class AssetMetrics(BaseModel):
    play: int | None = None
    like: int | None = None
    comment: int | None = None
    favorite: int | None = None
    share: int | None = None


class AssetCard(BaseModel):
    asset_id: int
    content_id: int
    platform: str
    account_id: int | None = None
    content_type: str
    title: str
    author_name: str
    author_id: str
    author_avatar: str = ""
    author_avatar_url: str = ""
    author_home_url: str = ""
    cover_url: str = ""
    cover_allowed: bool = False
    has_cover: bool = False
    url: str = ""
    published_at: str | None = None
    created_at: str | None = None
    synced_at: str | None = None
    duration_sec: int = 0
    auto_category: str = ""
    category_confidence: float = 0
    source_kind: str = ""
    size_bytes: int = 0
    playable: bool = False
    tier: str = ""
    download_status: str
    error: str = ""
    transcribe_status: str
    analyze_status: str
    understand_status: str
    metrics: AssetMetrics | None = None


class AssetContentBrief(BaseModel):
    id: int
    platform: str
    content_type: str = "video"
    title: str
    author_name: str
    author_id: str
    url: str
    published_at: str | None = None


class AssetFileInfo(BaseModel):
    relative_path: str
    video_file: str
    audio_file: str
    full_dir: str


class AssetStatusInfo(BaseModel):
    download: str
    transcribe: str
    analyze: str
    tier: str
    understand: str
    error: str


class AssetTranscript(BaseModel):
    language: str
    model: str
    segments: list[dict]
    full_text: str


class AssetAnalysis(BaseModel):
    summary: str
    tags: list[str]
    model: str


class AssetDetail(BaseModel):
    asset_id: int
    content: AssetContentBrief | None = None
    file: AssetFileInfo
    status: AssetStatusInfo
    metrics: AssetMetrics | None = None
    transcript: AssetTranscript | None = None
    analysis: AssetAnalysis | None = None


class AssetComment(BaseModel):
    comment_id: str
    nickname: str
    avatar: str
    content: str
    like_count: int
    ip_location: str
    created_at: str | None = None


class AssetCommentPage(BaseModel):
    total: int
    comments: list[AssetComment]


class DashboardAccountStats(BaseModel):
    total: int
    abnormal: int


class DashboardContentStats(BaseModel):
    total: int
    video: int
    article: int
    duration_sec: int


class DashboardJobStats(BaseModel):
    pending: int
    failed: int


class DashboardProcessing(DashboardJobStats):
    transcribed: int
    no_speech: int = 0
    understood: int


class DashboardPlatform(BaseModel):
    platform: str
    total: int
    video: int
    article: int
    play: int | None = None
    like: int | None = None
    comment: int | None = None
    favorite: int | None = None
    transcribed: int
    no_speech: int = 0
    categorized: int


class DashboardCategory(BaseModel):
    key: str
    label: str
    count: int


class DashboardTrendPoint(BaseModel):
    date: str
    added: int


class DashboardHotItem(BaseModel):
    title: str
    platform: str
    author: str
    play: int


class DashboardStorageRoot(BaseModel):
    id: int
    name: str
    path: str
    is_default: bool
    available: bool
    detail: str
    used_bytes: int


class DashboardStorage(BaseModel):
    used_bytes: int
    by_platform: dict[str, int]
    roots: list[DashboardStorageRoot]


class DashboardSummary(BaseModel):
    accounts: DashboardAccountStats
    accounts_error: int
    crawled_today: int
    jobs_pending: int
    jobs_failed: int
    hot_assets: list[DashboardHotItem]
    today_crawled: int
    week_crawled: int
    jobs: DashboardJobStats
    assets_total: int
    content: DashboardContentStats
    platforms: list[DashboardPlatform]
    categories: list[DashboardCategory]
    processing: DashboardProcessing
    engagement: dict[str, int | None]
    storage: DashboardStorage
    trend: list[DashboardTrendPoint]
    hot: list[DashboardHotItem]


class QueueJob(BaseModel):
    id: int
    job_type: str
    status: str
    attempts: int
    max_attempts: int
    priority: int
    error: str
    payload: dict
    target_title: str
    created_at: str | None = None
    locked_at: str | None = None
    run_after: str | None = None
    ai_schedule_held: bool
    ai_next_open_at: str | None = None
    ai_next_open_local: str | None = None
    updated_at: str | None = None


class QueueAlert(BaseModel):
    id: int
    kind: str
    severity: str
    status: str
    title: str
    message: str
    job_id: int | None = None
    job_type: str
    occurrences: int
    first_seen_at: str | None = None
    last_seen_at: str | None = None


class QueueAlertList(BaseModel):
    active: int
    alerts: list[QueueAlert]


PipelineSummaryOut = dict[str, dict[str, int]]


class AlertActionOut(BaseModel):
    id: int
    status: str


class AlertBulkOut(BaseModel):
    """组级操作的结果：``changed`` 是实际改动的告警条数。"""

    changed: int


class RetryAllOut(BaseModel):
    retried: int


class QueueCleanupPreviewOut(BaseModel):
    """「一键清除失败任务」的预览：先告诉用户会清掉什么，再让他确认。"""

    total: int = 0
    by_type: dict[str, int] = {}


class QueueCleanupOut(BaseModel):
    dismissed: int = 0
    # 按任务类型分开计数，前端据此说「清了 12 条视频理解、8 条转录」
    by_type: dict[str, int] = {}
    # 连带收尾的业务状态（同步记录 / 工作流步骤 / 素材下载状态 / 告警）。
    # 清掉任务却让素材一直转圈，就是在掩耳盗铃，所以这些数字要一起报出来。
    settled: dict[str, int] = {}


class AiScheduleWindowOut(BaseModel):
    days: list[int]
    start: str
    end: str


class AiScheduleControlledJobOut(BaseModel):
    job_type: str
    label: str


class AiScheduleOut(BaseModel):
    enabled: bool
    timezone: str
    windows: list[AiScheduleWindowOut]
    summary: list[str]
    is_open: bool
    next_open_at: str | None = None
    next_open_local: str | None = None
    controlled_jobs: list[AiScheduleControlledJobOut] = []


class AiScheduleUpdateOut(BaseModel):
    ok: bool = True
    schedule: AiScheduleOut


class JobStatusOut(BaseModel):
    id: int
    job_type: str
    status: str
    error: str
    attempts: int
    max_attempts: int
    run_id: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


# ---------- system / settings surfaces consumed by the UI ----------
class VersionOut(BaseModel):
    app_version: str
    git_commit: str
    build_time: str
    version_source: str
    db_revision: str
    db_head: str
    db_in_sync: bool


class RuntimeCapabilityOut(BaseModel):
    key: str
    label: str
    available: bool
    required: bool
    detail: str
    fix: str
    # 面向普通用户的「为什么现在用不了」。为空表示可用。
    user_message: str = ""


class RuntimeCapabilitiesOut(BaseModel):
    """运行能力探测（公开只读）。

    前端在用户**点下**依赖可选组件的操作前必须先查这个，否则用户会点了之后
    才收到一条语焉不详的失败——那是交互黑洞。只暴露"能不能用 / 缺什么 /
    怎么补"，不含任何凭证或路径隐私。
    """

    capabilities: list[RuntimeCapabilityOut] = []


class UpdateCheckOut(BaseModel):
    ok: bool = True
    current: str = ""
    latest: str = ""
    available: bool = False
    url: str = ""
    name: str = ""
    commit: str = ""
    expected_commit: str = ""
    message: str = ""
    retry_at: str | None = None
    source: str = ""


class UpdateStatusOut(BaseModel):
    enabled: bool
    current: str


class UpgradeStepOut(BaseModel):
    step: str
    status: str
    detail: str = ""
    at: str | None = None


class UpgradeJobOut(BaseModel):
    version: str = ""
    from_version: str = ""
    expected_commit: str = ""
    commit_verified: bool = False
    status: str = "idle"
    error: str = ""
    backup_path: str = ""
    reversible: bool = True
    db_restored: bool = False
    data_restored: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    steps: list[UpgradeStepOut] = []


class UpgradeStatusOut(BaseModel):
    enabled: bool = False
    busy: bool = False
    job: UpgradeJobOut | None = None
    error: str = ""
    restarting: bool = False


class StorageRootOut(BaseModel):
    id: int
    name: str
    path: str
    is_default: bool
    available: bool
    detail: str


class StorageRootCreatedOut(BaseModel):
    id: int
    available: bool
    detail: str


class OrphanReportOut(BaseModel):
    orphan_count: int
    orphans: list[str]


class FsRootOut(BaseModel):
    path: str
    exists: bool
    writable: bool


class FsRootsOut(BaseModel):
    roots: list[FsRootOut]


class FsEntryOut(BaseModel):
    name: str
    path: str
    is_dir: bool
    writable: bool
    is_link: bool


class FsListOut(BaseModel):
    path: str
    parent: str | None = None
    sep: str
    roots: list[FsRootOut]
    entries: list[FsEntryOut]


class CommentSettingsOut(BaseModel):
    top_pct: float
    budget: int
    min_comments: int
    min_likes: int
    weight: float
    pages: int
    per_page: int
    top_n: int
    interval: float
    with_sub_comments: bool


class BreakdownSettingsOut(BaseModel):
    prompt: str
    viral_multiple: float
    min_play: int
    min_like: int
    min_engagement_rate: float
    publish_within_days: int
    match_rule: str
    # 送入拆解的转录字符上限（长视频尾部信息不再被静默丢弃）。
    transcript_limit: int = 24000
    # 单次拆解的模型超时。带推理的模型实测需要 80~240 秒。
    timeout_sec: int = 300
    auto_transcribe: bool
    auto_understand: bool
    auto_breakdown: bool
    # 执行器：``external``（外部 agent 认领，平台发料）/ ``internal``（平台自己跑模型）。
    # 这是可回退的开关，不是单向切换——设回 internal 就恢复改造前的行为。
    executor: str = "external"
    # 外部认领次数用尽仍无人回传时，平台是否自己补跑一次。
    internal_fallback: bool = True
    # 认领租约时长（分钟）：agent 拿料后多久算失联、可被接管。
    claim_lease_min: int = 30
    # 一条素材最多被外部认领几次（含接管），超过即落可见 error 或兜底。
    max_attempts: int = 3
    # 爆点判据表（按影响力排序）。拆解提示词据此逐条对照并输出 hook_matches。
    hook_criteria: list[dict] = []


class BreakdownSettingsUpdateOut(BaseModel):
    ok: bool = True
    settings: BreakdownSettingsOut


class UnderstandSettingsOut(BaseModel):
    """视频理解的执行器配置。

    与 ``BreakdownSettingsOut`` 分开，理由不是「字段不同」，而是**两个功能可以各自配置**：
    合进一个响应会让前端拿拆解的值当理解的默认，用户改一处、另一处跟着变。
    """

    # ``internal``（平台自己跑）/ ``external``（外派给 Agent）/ ``off``（不运行）。
    executor: str = "internal"
    internal_fallback: bool = False
    claim_lease_min: int = 30
    max_attempts: int = 3


class UnderstandSettingsUpdateOut(BaseModel):
    ok: bool = True
    settings: UnderstandSettingsOut


class TranscribeSettingsOut(BaseModel):
    """转录执行方式设置：平台 worker 自己跑，或交给外部 GPU Agent。"""

    # ``internal``（worker 自己跑 faster-whisper）/ ``external``（外部 GPU Agent 认领）。
    executor: str = "internal"
    # 当前值来自哪里：``setting``（系统设置）或 ``env``（部署环境变量默认）。
    source: str = "env"
    # 部署环境变量给出的默认值，设置页用来提示「未保存时沿用哪个值」。
    env_default: str = "internal"


class TranscribeSettingsUpdateOut(BaseModel):
    ok: bool = True
    settings: TranscribeSettingsOut


class TranscribeAgentStatusOut(BaseModel):
    """转录队列水位与执行方式（系统设置页展示）。"""

    executor: str
    executor_source: str = "env"
    env_default: str = "internal"
    external_enabled: bool
    queued_jobs: int
    running_jobs: int
    running_external: int
    running_internal: int
    pending_assets: int
    pending_ready_assets: int = 0
    transcribing_assets: int
    lease_default_seconds: int = 300


class TranscribeEnqueueIn(BaseModel):
    limit: int = 500


class TranscribeEnqueueOut(BaseModel):
    scanned: int
    enqueued: int
    skipped: int
    remaining: int
    skipped_reasons: dict[str, int] = {}


class SyncSettingsOut(BaseModel):
    interval_min_minutes: int
    interval_max_minutes: int
    batch_min: int
    batch_max: int
    download_gap_min_seconds: float
    download_gap_max_seconds: float


class SyncSettingsUpdateOut(BaseModel):
    ok: bool = True
    settings: SyncSettingsOut


class ProcessDimensionOut(BaseModel):
    key: str
    name: str
    ask: str = ""


class ProcessSettingsOut(BaseModel):
    min_heat: int
    min_likes_floor: int
    budget: int
    top_pct: float
    weight_like: float
    weight_comment: float
    weight_play: float
    video_max_mb: float
    cover_max_mb: float
    low_confidence_threshold: float
    classify_enabled: bool
    use_cover: bool
    # 长视频分块理解：超过阈值切成带重叠的块，各块理解后汇总。
    chunk_threshold_sec: int = 600
    chunk_seconds: int = 300
    chunk_overlap_sec: int = 15
    # 视听信号（响度/镜头切换/运动量）驱动选段。
    signals_enabled: bool = True
    # 两级漏斗：本地小模型先圈重点区间，云端只精读入围部分（默认关）。
    prefilter_enabled: bool = False
    prefilter_min_chars: int = 3000
    prefilter_timeout_sec: int = 120
    auto_transcribe: bool
    auto_analyze: bool
    taxonomy: dict[str, str] = {}
    type_prompts: dict[str, dict[str, Any]] = {}
    common_dimensions: list[ProcessDimensionOut] = []


class DiagnosticCheckOut(BaseModel):
    name: str
    ok: bool
    detail: str = ""
    required: bool = True
    fix: str = ""


class DiagnosticsOut(BaseModel):
    checks: list[DiagnosticCheckOut]
    all_ok: bool
    required_ok: bool
    optional_failures: list[str] = []


# ---------- analytics / creator report ----------
class CreatorStatOut(BaseModel):
    author_id: str
    author_name: str
    platform: str
    content_count: int
    avatar: str = ""
    avatar_url: str = ""
    follower_count: int = 0
    verified: bool = False
    profile_id: int | None = None


class KeywordStatOut(BaseModel):
    task_id: int | None = None
    total_added: int = 0
    runs: int = 0


class MetricSnapshotOut(BaseModel):
    captured_at: str
    play: int | None = None
    like: int | None = None
    comment: int | None = None
    favorite: int | None = None
    share: int | None = None


class ReportItemOut(BaseModel):
    content_id: int
    asset_id: int | None = None
    title: str
    url: str
    platform: str
    published_at: str | None = None
    duration_sec: int = 0
    category: str
    play: int | None = None
    like: int | None = None
    comment: int | None = None
    favorite: int | None = None
    share: int | None = None
    engagement_rate: float | None = None
    viral: bool = False


class ReportTimespanOut(BaseModel):
    start: str
    end: str


class ReportOverviewOut(BaseModel):
    content_count: int
    snapshot_count: int
    avg_play: float
    median_play: float
    avg_like: float
    avg_comment: float
    avg_engagement_rate: float
    timespan: ReportTimespanOut | dict = {}


class ReportCadenceOut(BaseModel):
    by_weekday: list[dict]
    by_hour: list[dict]
    best_hours: list[int]


class ReportViralRulesOut(BaseModel):
    threshold_multiple: float
    count: int
    type_distribution: dict[str, int]
    avg_duration_sec: float
    avg_play: float
    top_hours: list[int]
    items: list[ReportItemOut]


class ReportPillarOut(BaseModel):
    category: str
    count: int
    share: float


class ReportBenchmarkOut(BaseModel):
    platform: str
    author_median_play: float
    platform_median_play: float
    author_vs_platform: float
    platform_content_count: int
    platform_snapshot_count: int


class ReportGapOut(BaseModel):
    category: str
    platform_median_play: float
    author_done: bool = False


class CreatorReportOut(BaseModel):
    author_id: str
    author_name: str
    platform: str
    overview: ReportOverviewOut
    cadence: ReportCadenceOut
    top: list[ReportItemOut]
    viral_rules: ReportViralRulesOut
    content_pillars: list[ReportPillarOut]
    benchmark: ReportBenchmarkOut
    gaps: list[ReportGapOut]


class CrawlTaskOut(BaseModel):
    id: int
    platform: str
    account_id: int | None = None
    keyword: str
    sort: str
    limit_per_run: int
    comment_mode: str
    to_candidate: bool
    min_play: int
    interval_minutes: int
    enabled: bool
    last_run_at: str | None = None
    last_attempt_at: str | None = None


class AssetArticle(BaseModel):
    asset_id: int
    title: str
    author_name: str
    platform: str
    url: str
    published_at: str | None = None
    cover_url: str
    html: str
    text: str


class AssetWorkflowStep(BaseModel):
    step: str
    status: str
    depends_on: list[str] = []
    blocked_by: list[str] = []
    job_id: int | None = None
    attempts: int = 0
    error: str = ""
    # 稳定原因码（如 ``no_assignment`` / ``executor_off`` / ``blocked_by``），前端按码
    # 翻译成「去配模型」这类可操作的话，而不是自己去猜 error 文案的含义。
    skip_reason: str = ""
    started_at: str | None = None
    finished_at: str | None = None


class AssetWorkflow(BaseModel):
    run_id: int | None = None
    asset_id: int
    kind: str = "content_processing"
    status: str
    error: str = ""
    created_at: str | None = None
    finished_at: str | None = None
    steps: list[AssetWorkflowStep]


class UnderstandingOut(BaseModel):
    asset_id: int
    status: str = "pending"
    understand_status: str
    process_tier: str = ""
    # status=skipped 时的原因码（not_video / no_assignment / left_empty / ...）。
    skip_reason: str = ""
    category: str = ""
    category_confidence: float = 0
    category_reason: str = ""
    low_confidence: bool = False
    understanding_confidence: float | None = None
    # 这条素材的爆点靠哪路证据（words/reaction/visual）——前端据此决定
    # 展示「台词定位」还是「画面/反应时间轴」。
    evidence_class: str = "words"
    # 客观视听信号与由它融合出的候选片段（含 drivers）。
    signals: dict | None = None
    moments: list = []
    chunk_count: int = 1
    chunk_plan: list = []
    dimensions: dict = {}
    summary: str = ""
    timeline: list = []
    model: str = ""
    prompt_version: str = ""
    usage: dict = {}
    routing: dict = {}
    error: str = ""


class TaskLogOut(BaseModel):
    id: int
    level: str
    message: str
    detail: dict = {}
    actor: str
    created_at: str | None = None


class JobLogsOut(BaseModel):
    job_id: int
    logs: list[TaskLogOut]


class CrawlRunOut(BaseModel):
    id: int
    job_id: int | None = None
    status: str
    account_id: int | None = None
    fetched: int
    added: int
    error: str
    started_at: str | None = None
    heartbeat_at: str | None = None
    finished_at: str | None = None


class BreakdownClaimView(BaseModel):
    """当前外部认领状态：谁在做、还剩多久。"""

    agent_name: str = ""
    lease_until: str | None = None
    remaining_minutes: int = 0
    attempts: int = 0


class KeywordSearchItem(BaseModel):
    """一条平台搜索结果（试搜原样返回，未入库）。"""

    external_id: str = ""
    content_type: str = "video"
    title: str = ""
    author_name: str = ""
    author_id: str = ""
    url: str = ""
    cover_url: str = ""
    # 指标各家给的不全（抖音有收藏/分享、B站只有播放/点赞/评论），缺省即 None。
    metrics: dict = {}
    # 该账号是否已把作者加入关注列表（按当前搜索账号判断；归档不算）。
    followed: bool = False
    followed_creator_id: int | None = None


class KeywordSearchOut(BaseModel):
    platform: str
    keyword: str
    sort: str
    account_id: int | None = None
    account_name: str = ""
    count: int
    items: list[KeywordSearchItem]
    # 搜索风控底座：是否命中缓存、本次预估消耗的上游页数、冷却/截断提示。
    cached: bool = False
    pages: int = 0
    warning: str = ""


class CrawledContentOut(BaseModel):
    """一条已采集入库的内容（不管有没有素材行）。"""

    content_id: int
    task_id: int | None = None
    platform: str
    external_id: str
    content_type: str = "video"
    title: str = ""
    author_name: str = ""
    author_id: str = ""
    url: str = ""
    cover_url: str = ""
    published_at: str | None = None
    created_at: str | None = None
    play: int | None = None
    like: int | None = None
    comment: int | None = None
    # 明确区分「内容存在」与「有没有素材行」：search_assets / get_asset_detail
    # 只认 asset_id，调用方不该拿 content_id 去试。
    has_asset: bool = False
    asset_id: int | None = None


class CrawledContentListOut(BaseModel):
    items: list[CrawledContentOut]
    count: int
    total: int


class BreakdownPending(BaseModel):
    asset_id: int
    status: Literal["pending", "doing", "error", "skipped"]
    error: str = ""
    # status=skipped 时的原因码（not_video / blocked_by:* / slot:* 等）。
    skip_reason: str = ""
    pipeline: AssetWorkflow | None = None
    # 有人在外部做时非空：前端据此显示「已被 X 接管，剩余 N 分钟」而不是「等待中」。
    claim: BreakdownClaimView | None = None
    # 当前执行器。前端不另调设置接口：这条响应就是它渲染的那个状态，多一次调用
    # 只会制造「状态与开关说法不一致」的时间窗口。
    executor: str = "external"


class BreakdownReport(BaseModel):
    asset_id: int
    status: Literal["done"]
    score: float
    verdict: str = ""
    sections: dict = {}
    comment_insights: dict = {}
    data_context: dict = {}
    understanding_available: bool = False
    model: str = ""
    prompt_version: str = ""
    usage: dict = {}
    created_at: str | None = None
    # 谁产出了这份报告：``internal`` / ``internal:fallback`` / ``external:<agent>``。
    # 改造后同一条素材可能先后经两条路径，报告页必须能说清「这份是谁做的」。
    produced_by: str = ""
    contract_version: str = ""
    pipeline: AssetWorkflow | None = None


BreakdownOut = BreakdownPending | BreakdownReport


class ModelCallAttemptOut(BaseModel):
    """One row of the model-call audit list.

    The endpoint keeps returning a JSON array for existing Skill/HTTP callers,
    while OpenAPI carries a concrete item type so the frontend can fail at
    typecheck time when a rendered field is renamed or removed.
    """

    id: int
    attempt_group_id: str
    work_type: str
    operation: str
    asset_id: int | None = None
    asset_title: str = ""
    job_id: int | None = None
    role: str
    provider_id: int | None = None
    provider_name: str = ""
    model_id: int | None = None
    model_key: str = ""
    status: str
    error_class: str = ""
    error_message: str = ""
    http_status: int | None = None
    duration_ms: int = 0
    usage: dict = {}
    request_meta: dict = {}
    created_at: str | None = None
    finished_at: str | None = None


# ---------- model access ----------
class ModelCapabilityOut(BaseModel):
    value: bool = False
    source: str = ""
    config_revision: int = 0
    protocol: str = ""
    detail: str = ""
    transport: str | None = None
    # 这条能力是从一条作废的实测结论退回来的（能力表接管）。页面据此说明
    # 「为什么之前显示失败、现在又能用」，否则用户会以为结论在乱跳。
    replaced_probe: bool = False


class ModelOut(BaseModel):
    id: int
    provider_id: int
    provider_name: str = ""
    provider_protocol: str = ""
    protocol: str = ""
    protocol_source: str = "inherit"
    protocol_override: str | None = None
    provider_base_url: str = ""
    provider_enabled: bool = False
    model_key: str
    display_name: str = ""
    import_source: str = ""
    enabled: bool = True
    capabilities: dict[str, ModelCapabilityOut] = {}
    probe_status: str = "untested"
    probe_error: str = ""
    probe_started_at: str | None = None
    probed_at: str | None = None
    assigned_work_types: list[str] = []


class ProviderOut(BaseModel):
    id: int
    name: str
    preset_key: str = ""
    protocol: str
    base_url: str
    credential_source: str = "api_key"
    has_api_key: bool = False
    api_key_masked: str = ""
    config_revision: int = 1
    enabled: bool = True
    last_test_status: str = ""
    last_test_at: str | None = None
    last_test_error: str = ""
    balance_amount: float | None = None
    balance_error: str = ""
    balance_updated_at: str | None = None
    latency_ms: int | None = None
    latency_error: str = ""
    latency_updated_at: str | None = None


class SetupStateOut(BaseModel):
    stage: str
    action: str
    title: str
    ready: bool
    provider_count: int = 0
    enabled_provider_count: int = 0
    model_count: int = 0
    enabled_model_count: int = 0
    assigned_work_types: list[str] = []
    configured_work_types: list[str] = []
    missing_work_types: list[str] = []
    unverified_work_types: list[str] = []
    # **允许**留空的槽位（静态）：前端永远给出「指定模型 / 留空」两个选项，
    # 不因为执行方暂时是外派才把选项放出来。
    leave_empty_work_types: list[str] = []
    # 已经留空、且会因此真的跳过步骤的槽位（视频理解在执行方=平台自己跑时）。
    # 不是错误，但状态条不能报「全部就绪」。
    skipped_work_types: list[str] = []
    # 用户点过「留空」的槽位。与上面那份的区别：这份是**选择**，上面那份是**后果**。
    left_empty_work_types: list[str] = []


class AssignmentOut(BaseModel):
    work_type: str
    primary_model_id: int | None = None
    primary_model: ModelOut | None = None
    fallback_model_id: int | None = None
    fallback_model: ModelOut | None = None
    auto_configured: bool = False
    legacy_pending_validation: bool = False
    configured: bool = False
    primary_configured: bool = False
    # 用户点过「留空」：这是一份选择，不是「还没配」。自动配置看这一位。
    left_empty: bool = False
    # 能不能留空：与执行方无关，界面永远给出「指定模型 / 留空」两个选项。
    can_leave_empty: bool = False
    # 留空会不会真的跳过步骤（功能开着却没配模型）。true 时界面必须把后果说清。
    empty_skips_steps: bool = False
    # 留空即不运行：这个槽位空着是「用户的选择」，不是「配置缺失」。
    optional: bool = False
    required_capabilities: list[str] = []
    # 「检索类」槽位（语义检索 / 重排）：素材不动，只在用户搜索时被调用。
    # 前端据此把它们单独成组——混在加工槽位里会让人以为不配就没素材。
    retrieval: bool = False
    # 这个槽位不配时，用户会失去什么（一句话）。检索类槽位专用：
    # 「配了有什么用」必须写在卡片上，否则用户不知道这个模型是干什么的。
    missing_capability_note: str = ""


class AssignmentListOut(BaseModel):
    assignments: list[AssignmentOut]
    models: list[ModelOut]
    setup_state: SetupStateOut


class ModelsOut(BaseModel):
    models: list[ModelOut]


class ReconcileProbesOut(BaseModel):
    recovered: int = 0
    models: list[ModelOut]


class ModelImportOut(BaseModel):
    models: list[ModelOut]
    removed: list[str] = []
    kept_in_use: list[str] = []
    probe_requested: dict[str, bool] = {}


class ProviderImportOut(ModelImportOut):
    provider: ProviderOut


class XingsuanCaptchaOut(BaseModel):
    """登录失败到阈值后星算要求的图形验证码（data URL，直接可显示）。"""

    id: str
    image_data_url: str


class XingsuanLoginIn(BaseModel):
    email: str
    # 密码只在请求体内出现一次，不入库、不进日志，也不回显。
    password: str
    captcha_id: str = ""
    captcha_code: str = ""


class XingsuanLoginOut(BaseModel):
    """账号接入结果。

    ``status``：``ok`` 已配好 / ``need_captcha`` 需图形验证码（带 ``captcha``）/
    ``invalid_credentials`` 密码错误 / ``error`` 其它失败。
    ``provider``、``models`` 只在 ``ok`` 时有值；``assignments_pending`` 列出还需
    等检测跑完才会自动分配的工作槽位。
    """

    status: str
    message: str = ""
    captcha: XingsuanCaptchaOut | None = None
    provider: ProviderOut | None = None
    models: list[ModelOut] = []
    model_count: int = 0
    removed: list[str] = []
    kept_in_use: list[str] = []
    probe_requested: dict[str, bool] = {}
    assign_pending: list[str] = []
    key_created: bool = False


class XingsuanAssignOut(BaseModel):
    """探测进度与自动分配结果，供前端轮询。"""

    probe_status: dict[str, int] = {}
    probing: bool = False
    filled_work_types: list[str] = []
    setup_state: SetupStateOut


class ProviderTestOut(BaseModel):
    ok: bool
    message: str = ""


class ModelNamesOut(BaseModel):
    models: list[str]


class LegacyMigrationOut(BaseModel):
    detected: bool = False
    claimed: bool = False
    needs_api_key: bool = False
    pending_validation: list[str] = []
    message: str = ""


class OkOut(BaseModel):
    ok: bool = True


class AccountDeleteOut(BaseModel):
    ok: bool = True
    soft_deleted: bool = True
    kept_contents: int = 0


class RemoteSourceOut(BaseModel):
    remote_id: str
    title: str = ""


class SyncRunOut(BaseModel):
    id: int
    job_id: int | None = None
    started_at: str | None = None
    heartbeat_at: str | None = None
    finished_at: str | None = None
    status: str
    fetched: int = 0
    added: int = 0
    updated: int = 0
    queued: int = 0
    error: str = ""


class SubscriptionDeletedOut(BaseModel):
    ok: bool = True
    deactivated_sources: int = 0
    kept_contents: int = 0


class FollowedCreatorOut(BaseModel):
    id: int
    account_id: int
    platform: str
    author_id: str
    author_name: str = ""
    avatar: str = ""
    avatar_url: str = ""
    home_url: str = ""
    signature: str = ""
    verified: bool = False
    follower_count: int = 0
    like_count: int = 0
    profile_id: int | None = None
    sync_enabled: bool = True
    sync_videos: bool = False
    full_sync: bool = False
    last_synced_at: str | None = None
    # 关注时间 = 本系统首次见到这段关注的时间（订阅行创建时间）。平台不返回关注
    # 时间戳，抖音/B站的关注列表接口都没有这个字段，所以这是唯一真实的来源。
    followed_at: str | None = None
    # 非空 = 已归档（软删）。归档的博主只在 ``archived=true`` 时返回。
    archived_at: str | None = None


class FollowedRefreshOut(BaseModel):
    count: int
    cached: bool = False
    cooling: bool = False
    # 平台上仍然关注、但用户已归档的人数。刷新**不会**把他们拽回列表（归档是
    # 用户意图），但也不能让用户以为"拉了 508 个怎么只多出来 474 个"——
    # 数字对不上必须有解释，否则就是又一次"静默"。
    archived: int = 0


class UnfollowOut(BaseModel):
    ok: bool = True
    deactivated_sources: int = 0
    kept_contents: int = 0


class ApiKeyOut(BaseModel):
    id: int
    name: str
    prefix: str
    scopes: list[str]
    rate_limit_per_min: int
    enabled: bool
    last_used_at: str | None = None
    created_at: str


class ApiKeyCreatedOut(BaseModel):
    id: int
    name: str
    api_key: str
    scopes: list[str]


class ApiCallLogOut(BaseModel):
    id: int
    key_id: int | None = None
    # Key 名字 / 前缀由后端关联 api_key 表给出。只回 key_id 的话，普通人只看到
    # 一个数字，分不清是哪个 Key 在调；Key 被删后也还能认出「这是已删除的 Key」。
    key_name: str | None = None
    key_prefix: str | None = None
    tool: str
    # 人话版动作名与一句说明（目录见 app/core/call_log_catalog.py）。
    # tool 原样保留：要排错的人仍可按标识搜日志。
    action: str = ""
    action_summary: str = ""
    params_summary: str = ""
    status: str
    duration_ms: int = 0
    created_at: str


# ---------- asset action / export contracts ----------
class AssetDeleteOut(BaseModel):
    ok: bool
    asset_id: int
    audit_id: int
    job_id: int
    status: str


class JobRefOut(BaseModel):
    job_id: int | None = None
    status: str | None = None
    run_id: int | None = None
    tier: str | None = None
    ai_schedule_held: bool | None = None
    ai_next_open_at: str | None = None
    # 平台明确不做这一步时非空（原因码，见 app/services/understand_dispatch.py）。
    # 没有它，调用方只能从 ``job_id is None`` 猜「是跳过了还是建失败了」。
    skipped: str | None = None
    # 与 skipped 配套的人话解释（后端兜底；前端通常按原因码本地翻译）。
    hint: str | None = None


class BreakdownDispatchOut(JobRefOut):
    """拆解入队结果：如实告知走了哪条执行路径。

    外部模式下 ``job_id`` 为 ``None``——那不是失败，而是「已排入外部队列」。
    没有这个字段，前端只能靠 ``job_id is None`` 猜，猜错就会把正常排队
    显示成「任务创建失败」。
    """

    executor: Literal["internal", "external"] = "internal"
    prerequisites: str | None = None
    skip_reason: str = ""


class ExportDoc(BaseModel):
    title: str
    platform: str
    author: str
    url: str
    transcript: str
    summary: str
    tags: list[str]


class ExportOut(BaseModel):
    """Markdown export shape; ``format=json`` returns a bare ``ExportDoc[]``."""

    format: str
    content: str


class ArticleImportOut(BaseModel):
    asset_id: int
    content_id: int
    title: str
    author_name: str
    already_existed: bool


class AssetModelCallOut(ModelCallAttemptOut):
    pass


# ---------- 语义检索 ----------
class SemanticHit(AssetCard):
    """一条语义命中：完整的素材卡片 + 相关度。

    继承 ``AssetCard`` 而不是另开一套字段：搜索结果和普通列表必须能共用同一张
    卡片组件，否则「按意思搜」会变成另一个世界的素材（没封面、不能播、点不了详情）。
    """

    score: float = 0
    source_text_chars: int = 0


class SemanticSearchOut(BaseModel):
    items: list[SemanticHit]
    count: int
    # 这次结果有没有被重排模型重新排过。用户在界面上能看出「用的是二审还是一审」。
    reranked: bool = False
    vector_model: str = ""
    rerank_model: str = ""
    # 模型/维度变了且旧向量不能再用：本次返回空结果，已自动排队重建。
    needs_rebuild: bool = False


class SemanticStatusOut(BaseModel):
    model_key: str = ""
    ready: bool = False
    asset_total: int = 0
    indexed: int = 0
    missing: int = 0
    rerank_model_key: str = ""
    # ready=false 时说清缺的是哪一步；ready=true 且没建索引时说「还没建」。
    reason: str = ""
    spec_id: int | None = None
    dimensions: int = 0
    needs_rebuild: bool = False


class SemanticIndexOut(BaseModel):
    ok: bool = True
    job_id: int = 0
    queued: int = 0


class SemanticClearOut(BaseModel):
    ok: bool = True
    removed: int = 0


# ---------- 博主蒸馏（creator-distill） ----------
class CreatorDistillOptionsIn(BaseModel):
    selection: str = "recent"
    max_works: int | None = None
    auto_transcribe: bool = True
    auto_download_missing: bool = False


class CreatorDistillPreviewIn(BaseModel):
    platform: str = Field(min_length=1, max_length=32)
    author_id: str = ""
    author_name: str = ""
    track: str
    options: CreatorDistillOptionsIn = Field(default_factory=CreatorDistillOptionsIn)


class CreatorDistillStartIn(CreatorDistillPreviewIn):
    pass


class ArticleAuthorOut(BaseModel):
    platform: str
    author_id: str = ""
    author_name: str = ""
    author_key: str
    author_id_fallback: bool = False
    article_count: int = 0
    latest_published_at: str | None = None
    latest_title: str = ""


class CreatorDistillAuthorListOut(BaseModel):
    items: list[ArticleAuthorOut] = []
    count: int = 0


class CreatorDistillWorkOut(BaseModel):
    content_id: int
    asset_id: int | None = None
    title: str = ""
    published_at: str | None = None
    duration_sec: int = 0
    status: str = ""
    has_transcript: bool = False
    has_understanding: bool = False
    has_craft: bool = False
    auto_category: str = ""
    chars: int = 0
    error: str = ""


class CreatorDistillExcludedOut(BaseModel):
    content_id: int
    title: str = ""
    reason: str = ""


class CreatorDistillCorpusOut(BaseModel):
    platform: str = ""
    author_id: str = ""
    author_name: str = ""
    works: list[CreatorDistillWorkOut] = []
    counts: dict[str, int] = {}
    excluded_reasons: list[CreatorDistillExcludedOut] = []
    window: dict[str, str | None] = {}
    corpus_hash: str = ""


class CreatorDistillModelCheckOut(BaseModel):
    work_type: str
    configured: bool = False
    usable: bool = False


class CreatorDistillModelsOut(BaseModel):
    ready: bool = False
    required: list[CreatorDistillModelCheckOut] = []


class CreatorDistillEstimateOut(BaseModel):
    video_calls: int = 0
    text_calls: int = 0
    works: int = 0


class CreatorDistillRunBriefOut(BaseModel):
    id: int
    status: str
    stage: str = ""
    progress: dict[str, Any] = {}
    created_at: str | None = None
    finished_at: str | None = None


class CreatorDistillLastRunOut(BaseModel):
    run_id: int
    status: str
    finished_at: str | None = None
    corpus_hash: str = ""
    works_count: int = 0
    contract_version: str = ""


class CreatorDistillPreviewOut(BaseModel):
    track: str
    platform: str
    author_id: str
    author_name: str = ""
    options: CreatorDistillOptionsIn
    corpus: CreatorDistillCorpusOut
    models: CreatorDistillModelsOut
    active_run: CreatorDistillRunBriefOut | None = None
    last_done_run: CreatorDistillLastRunOut | None = None
    estimate: CreatorDistillEstimateOut
    can_start: bool = False
    blockers: list[str] = []


class CreatorDistillStartOut(BaseModel):
    run_id: int
    status: str


class CreatorDistillRunOut(BaseModel):
    id: int
    platform: str
    author_id: str
    author_name: str = ""
    track: str
    status: str
    stage: str = ""
    progress: dict[str, Any] = {}
    error: str = ""
    contract_version: str = ""
    produced_by: str = "platform"
    model: str = ""
    corpus_hash: str = ""
    parent_run_id: int | None = None
    counts: dict[str, Any] = {}
    window: dict[str, Any] = {}
    has_report: bool = False
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str | None = None


class CreatorDistillRunListOut(BaseModel):
    items: list[CreatorDistillRunOut] = []
    count: int = 0


class CreatorDistillRunDetailOut(CreatorDistillRunOut):
    options: dict[str, Any] = {}
    corpus: CreatorDistillCorpusOut = Field(default_factory=CreatorDistillCorpusOut)
    validation: dict[str, Any] = {}
    report: dict[str, Any] | None = None
    usage: dict[str, Any] = {}
    diff: dict[str, Any] | None = None
    prior_snapshot: dict[str, Any] | None = None


class CreatorDistillCancelOut(BaseModel):
    run_id: int
    status: str
    cancelled: bool = True
