from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.utcnow()


class PlatformAccount(Base):
    """一个平台账号一行。status: active/expired/unchecked/error"""

    __tablename__ = "platform_account"
    __table_args__ = (
        Index(
            "uq_platform_account_platform_external_id",
            "platform",
            "external_id",
            unique=True,
            postgresql_where=text("is_system = false AND external_id <> ''"),
            sqlite_where=text("is_system = 0 AND external_id <> ''"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)  # bilibili/douyin/wechat_mp/xhs
    display_name: Mapped[str] = mapped_column(String(128), default="")
    external_id: Mapped[str] = mapped_column(String(128), default="")  # dedeuserid / sec_user_id 等
    credential_kind: Mapped[str] = mapped_column(String(16), default="cookie")  # cookie / browser
    status: Mapped[str] = mapped_column(String(16), default="unchecked")
    status_message: Mapped[str] = mapped_column(String(512), default="")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)  # 历史迁移/系统导入的隐藏归属
    # 账号级「同步总开关」（沉默期）：False = 该账号所有同步/调用一律禁止（源头拦截）。
    # 与订阅级 enabled 是与门关系：订阅开着但总开关关掉，照样不排队、不执行。
    sync_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    last_crawl_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 采集公平轮换
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 账号级存储根：NULL = 用默认根目录。两个账户可共用同一根，也可各指一个。
    storage_root_id: Mapped[int | None] = mapped_column(
        ForeignKey("storage_root.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    credential: Mapped["AccountCredential | None"] = relationship(
        back_populates="account", uselist=False, cascade="all, delete-orphan"
    )


class AccountCredential(Base):
    """凭证密文，与账号一对一。明文 JSON 结构按平台约定，见 modules/*。"""

    __tablename__ = "account_credential"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("platform_account.id"), unique=True)
    ciphertext: Mapped[str] = mapped_column(Text)  # base64(nonce + AES-GCM payload)
    enc_algo: Mapped[str] = mapped_column(String(32), default="aes-gcm-v1")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    account: Mapped[PlatformAccount] = relationship(back_populates="credential")


class CredentialAuditLog(Base):
    __tablename__ = "credential_audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    # create/update/read/check/delete/verify（verify = 登录后/更新凭证后的真实探活）
    action: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(64), default="admin")  # admin / api_key:<id> / scheduler
    detail: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SystemSetting(Base):
    """键值配置：admin_password_hash、存储目录等。"""

    __tablename__ = "system_setting"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AdminSession(Base):
    """Persisted admin session. Only the SHA-256 digest of the bearer token is stored."""

    __tablename__ = "admin_session"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuthRateEvent(Base):
    """One login attempt, counted by a sliding five-minute window.

    Fixed buckets let a caller spend a full budget just before a boundary and
    another just after it.  Event rows make the window exact and still give the
    worker a bounded retention table to prune.
    """

    __tablename__ = "auth_rate_event"
    __table_args__ = (Index("ix_auth_rate_event_key_created", "key", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(96), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)


# ============================================================
# P2：存储 / 订阅同步 / 内容与素材
# ============================================================


class StorageRoot(Base):
    """素材保存根目录。路径一律 storage_root + relative_path，兼容三系统。"""

    __tablename__ = "storage_root"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    # 各系统路径：Linux/macOS 挂载路径、Windows 盘符或 UNC。留空表示该系统未配置。
    path: Mapped[str] = mapped_column(String(512))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Subscription(Base):
    """追踪源：某账号下我跟踪的一个来源（博主 / 收藏夹 / 合集）。

    **这是"我跟踪了什么"的唯一真相**：是否开启同步看 ``enabled``，
    只同步新发布看 ``only_new``，上次同步时间看 ``last_sync_at``。
    博主类的行再按 ``(platform, remote_id)`` 去 ``creator_profile`` 补头像/粉丝等资料，
    资料与关系分开存，避免同一个开关在两个地方各存一份而漂移。
    """

    __tablename__ = "subscription"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "source_type", "remote_id",
            name="uq_subscription_account_source_remote",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("platform_account.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    source_type: Mapped[str] = mapped_column(String(32))  # favorite / creator / collection / like
    remote_id: Mapped[str] = mapped_column(String(128))  # 收藏夹ID / UP主mid / 合集ID
    title: Mapped[str] = mapped_column(String(256), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # creator 订阅专用：是否同步该博主名下的视频。
    # 与 ``enabled``（关注关系是否跟踪）是两件事——导入关注列表默认跟踪关系，
    # 但拉取博主投稿必须由用户手动开启（对齐抖小云的独立开关）。
    sync_videos: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_download: Mapped[bool] = mapped_column(Boolean, default=False)
    # NULL = inherit the global random interval.  A non-null value is an
    # explicit subscription-level fixed interval (including an explicit 360).
    interval_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    subdir_template: Mapped[str] = mapped_column(String(256), default="{platform}/{account}/{creator}/{date}")
    # 订阅级存储根覆盖：NULL = 继承账号绑定（再回退默认根）。
    storage_root_id: Mapped[int | None] = mapped_column(
        ForeignKey("storage_root.id", ondelete="SET NULL"), nullable=True
    )
    # Three-state processing overrides: None = inherit global, False = explicit
    # off, True = explicit on.  False must never be used as "unset".
    auto_transcribe: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    auto_analyze: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # 同步设置（迁移 0008）：过滤 / 截断 / 只新 / 画质 / 评论门控
    min_play: Mapped[int] = mapped_column(Integer, default=0)  # 最低播放量门槛，0=不限
    publish_after_days: Mapped[int] = mapped_column(Integer, default=0)  # 只同步最近 N 天，0=不限
    max_items: Mapped[int] = mapped_column(Integer, default=50)  # 单次同步最多入库条数
    only_new: Mapped[bool] = mapped_column(Boolean, default=True)  # 只入库新内容
    download_quality: Mapped[str] = mapped_column(String(16), default="best")  # best/1080/720/audio
    # Comment policy is an enum rather than two different meanings of one bool.
    # off = never enqueue, gate = global heat gate, force = bypass the gate.
    comment_mode: Mapped[str] = mapped_column(String(16), default="gate", server_default="gate")
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 最后一次**尝试**同步的时间（无论成败）。用于失败退避：last_sync_at 只在成功时更新，
    # 拿它判到期会让持续失败的订阅被反复入队、在风控期反复打平台。
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def with_comments(self) -> bool:
        """Read-only compatibility projection for legacy response consumers."""
        return self.comment_mode == "force"

    @with_comments.setter
    def with_comments(self, value: bool | None) -> None:
        self.comment_mode = "force" if value else "gate"

class ContentSource(Base):
    """内容来源关系：同一账号内同一视频可来自多个订阅；取消订阅只停用来源。"""

    __tablename__ = "content_source"
    __table_args__ = (
        Index(
            "uq_content_source_content_subscription",
            "content_id",
            "subscription_id",
            unique=True,
            postgresql_where=text("subscription_id IS NOT NULL"),
            sqlite_where=text("subscription_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[int] = mapped_column(ForeignKey("content_item.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("platform_account.id", ondelete="SET NULL"), nullable=True, index=True
    )
    subscription_id: Mapped[int | None] = mapped_column(
        ForeignKey("subscription.id", ondelete="SET NULL"), nullable=True, index=True
    )
    link_kind: Mapped[str] = mapped_column(String(16), default="subscription")
    source_ref: Mapped[str] = mapped_column(String(256), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SyncRun(Base):
    """一次订阅同步的执行记录。"""

    __tablename__ = "sync_run"
    __table_args__ = (
        # 同一订阅同一时刻只能有一次 running 的同步：两个并发触发各自查到
        # 「没有 running」再插入，会出现两条同时写进度、互相覆盖计数。
        Index(
            "uq_sync_run_active_subscription",
            "subscription_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    subscription_id: Mapped[int] = mapped_column(ForeignKey("subscription.id", ondelete="CASCADE"), index=True)
    # 发起这次运行的队列任务。API 只提交命令，运行记录通过 job_id 可追溯到执行平面。
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 心跳索引供超时回收扫描（WHERE heartbeat_at < now）使用；迁移里早已建了同名
    # 索引，但模型没声明 → create_all 路径（桌面首次启动）会漏掉，这里补齐。
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/success/error
    fetched: Mapped[int] = mapped_column(Integer, default=0)
    added: Mapped[int] = mapped_column(Integer, default=0)
    # 全量同步（only_new=false）时被刷新的已有内容条数；只看 added 看不出全量是否生效。
    updated: Mapped[int] = mapped_column(Integer, default=0)
    # 全量同步这一轮**补排**了多少个下载（已入库但没文件的视频）。全量的承诺是
    # 「所有视频都下载」，光看 added 会以为全量什么都没干。
    queued: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(String(512), default="")


class ContentItem(Base):
    """统一内容表：抓取或订阅得到的一条内容（视频/文章）。"""

    __tablename__ = "content_item"
    __table_args__ = (
        UniqueConstraint(
            "platform", "external_id", "account_id",
            name="uq_content_item_platform_external_account",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("platform_account.id", ondelete="RESTRICT"), index=True
    )
    platform: Mapped[str] = mapped_column(String(32), index=True)
    external_id: Mapped[str] = mapped_column(String(128), index=True)  # 平台侧内容ID
    content_type: Mapped[str] = mapped_column(String(16), default="video")  # video / article / image
    title: Mapped[str] = mapped_column(String(512), default="")
    author_name: Mapped[str] = mapped_column(String(128), default="")
    author_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    url: Mapped[str] = mapped_column(String(1024), default="")
    cover_url: Mapped[str] = mapped_column(String(1024), default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_sec: Mapped[int] = mapped_column(Integer, default=0)  # 视频时长，秒；判类/分档参考
    auto_category: Mapped[str] = mapped_column(String(32), default="")  # 自动判类结果（类型枚举）
    category_confidence: Mapped[float] = mapped_column(Float, default=0)
    source_kind: Mapped[str] = mapped_column(String(16), default="")  # crawl / subscription
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # crawl_task.id 或 subscription.id
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ContentMetricSnapshot(Base):
    """互动指标快照：每次抓取存一行，才能画趋势走势。"""

    __tablename__ = "content_metric_snapshot"
    __table_args__ = (
        # 素材列表按点赞排序时，每行要取「该内容最新一条快照」。复合索引让这个
        # 相关子查询走 COVERING INDEX 直接拿到 like，不回表（实测 43ms → 24ms）。
        # 顺序必须 content_id → captured_at → id，与 ORDER BY captured_at DESC, id DESC 对应。
        Index("ix_cms_content_captured", "content_id", "captured_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[int] = mapped_column(ForeignKey("content_item.id", ondelete="CASCADE"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    # NULL means the platform did not provide the field; zero is a measured value.
    play: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    like: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    comment: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    favorite: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    share: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class MediaAsset(Base):
    """素材文件：内容下载到本地后的产物，跟踪下载/转录/分析三态。"""

    __tablename__ = "media_asset"
    __table_args__ = (
        # 素材列表默认 WHERE deleted_at IS NULL ORDER BY id DESC，是打开首页的第一个
        # 查询。deleted_at 选择度极低（几乎全 NULL），单列索引帮不上排序，带上 id
        # 才能省掉一次 TEMP B-TREE。
        Index("ix_media_asset_deleted_id", "deleted_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[int] = mapped_column(ForeignKey("content_item.id", ondelete="CASCADE"), index=True)
    storage_root_id: Mapped[int | None] = mapped_column(ForeignKey("storage_root.id"), nullable=True)
    relative_path: Mapped[str] = mapped_column(String(512), default="")  # 目录，相对 storage_root
    video_file: Mapped[str] = mapped_column(String(256), default="")
    audio_file: Mapped[str] = mapped_column(String(256), default="")
    download_status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/downloading/done/error/skipped
    transcribe_status: Mapped[str] = mapped_column(String(16), default="pending")
    analyze_status: Mapped[str] = mapped_column(String(16), default="pending")
    process_tier: Mapped[str] = mapped_column(String(16), default="")  # ""/basic/advanced
    understand_status: Mapped[str] = mapped_column(String(16), default="pending")
    error: Mapped[str] = mapped_column(String(512), default="")
    # 两阶段删除：先隐藏并入队清理文件，worker 成功后物理删除；失败保留此标记可重试。
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ============================================================
# P3：任务队列 / 转录
# ============================================================


class JobQueue(Base):
    """基于 PG 的任务队列。SELECT ... FOR UPDATE SKIP LOCKED 取任务，不引入 Redis。

    状态取值：``queued`` / ``running`` / ``done`` / ``error`` /
    ``dismissed``。最后一个只在「用户主动清掉一条失败任务」时出现，见
    ``app/services/queue_cleanup.py``：**不物理删除**任务行，因为
    ``pipeline_step.job_id`` 是指向它的外键、历史记录也靠它回查；把它标成
    ``dismissed`` 同样能让它从界面消失，但「为什么失败」这件事还留在库里。
    """

    __tablename__ = "job_queue"
    __table_args__ = (
        # A dedup key is only unique while a job is active.  Completed and
        # failed jobs must not prevent a later instance of the same command.
        Index(
            "uq_job_queue_active_dedup_key",
            "dedup_key",
            unique=True,
            postgresql_where=text("dedup_key IS NOT NULL AND status IN ('queued', 'running')"),
            sqlite_where=text("dedup_key IS NOT NULL AND status IN ('queued', 'running')"),
        ),
        # worker 每 2 秒轮询 WHERE status='queued' AND run_after<=now。
        # 单列索引只能用一个条件，复合索引让两条同时命中。
        Index("ix_job_queue_status_run_after", "status", "run_after"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    job_type: Mapped[str] = mapped_column(String(32), index=True)  # download / transcribe / analyze / sync / crawl
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    # queued / running / done / error / dismissed（用户主动清掉，见 queue_cleanup）
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    error: Mapped[str] = mapped_column(Text, default="")
    # Canonical hash of job_type + payload.  NULL is kept for jobs submitted
    # with dedup=False and for legacy rows that predate the migration.
    dedup_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # worker 执行期间定期刷新；只按 locked_at 判超时会把仍在跑的长任务误回收。
    # 索引供超时回收扫描使用（create_all 路径也要有，故在此声明）。
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class PipelineRun(Base):
    """One durable content-processing DAG for an asset.

    ``job_queue`` is the technical execution plane; this row is the business
    workflow state.  A run is created only after a local asset is usable
    (normally after download), and all processing actions for that asset share
    its active run so retries cannot diverge into parallel chains.
    """

    __tablename__ = "pipeline_run"
    __table_args__ = (
        # 同一条素材同一时刻只能有一个活动 run。没有这条约束时，两个并发请求
        # 各自查到「没有活动 run」再分别插入，后续步骤又各自入队，既出现两条
        # 并行的加工链，也会让同一 job 被两个步骤共享（job_id 撞车）。
        Index(
            "uq_pipeline_run_active_asset_kind",
            "asset_id",
            "kind",
            unique=True,
            postgresql_where=text("status IN ('waiting', 'queued', 'running')"),
            sqlite_where=text("status IN ('waiting', 'queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32), default="content_processing", index=True)
    # waiting/queued/running/done/error/cancelled
    status: Mapped[str] = mapped_column(String(24), default="waiting", index=True)
    error: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PipelineStep(Base):
    """A node in a :class:`PipelineRun` with explicit prerequisites."""

    __tablename__ = "pipeline_step"
    __table_args__ = (
        UniqueConstraint("run_id", "step", name="uq_pipeline_step_run_step"),
        Index("ix_pipeline_step_status_job", "status", "job_id"),
        # 一个队列任务最多只能被一个步骤持有。历史 bug：两个步骤共享同一个 dedup
        # job 时，先收尾的那个把步骤标 done，另一个永远停在 queued。
        Index(
            "uq_pipeline_step_job_id",
            "job_id",
            unique=True,
            postgresql_where=text("job_id IS NOT NULL"),
            sqlite_where=text("job_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("pipeline_run.id", ondelete="CASCADE"), index=True
    )
    step: Mapped[str] = mapped_column(String(32), index=True)
    # waiting_prerequisite/ready/queued/running/done/error/skipped/external
    status: Mapped[str] = mapped_column(String(24), default="waiting_prerequisite", index=True)
    # 稳定原因码（skipped 时才有值，见 app/services/understand_dispatch.py）。
    # 存码不存句子：前端按码翻译，文案改了历史行还能读。
    skip_reason: Mapped[str] = mapped_column(String(64), default="")
    depends_on: Mapped[list] = mapped_column(JSON, default=list)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_queue.id", ondelete="SET NULL"), nullable=True, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Transcript(Base):
    """转录结果：分段 JSON + 全文。"""

    __tablename__ = "transcript"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("media_asset.id", ondelete="CASCADE"), unique=True)
    language: Mapped[str] = mapped_column(String(16), default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    segments: Mapped[list] = mapped_column(JSON, default=list)  # [{start,end,text}]
    full_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ============================================================
# P5：关键词采集
# ============================================================


class CrawlTask(Base):
    """关键词采集任务。"""

    __tablename__ = "crawl_task"

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("platform_account.id", ondelete="SET NULL"), nullable=True, index=True
    )  # 空 = 自动轮换；指定则固定账号
    keyword: Mapped[str] = mapped_column(String(256))
    sort: Mapped[str] = mapped_column(String(16), default="popular")  # popular / latest
    limit_per_run: Mapped[int] = mapped_column(Integer, default=50)
    # Crawl defaults to no comment enrichment; an explicit force is opt-in.
    comment_mode: Mapped[str] = mapped_column(String(16), default="off", server_default="off")
    to_candidate: Mapped[bool] = mapped_column(Boolean, default=True)  # 视频是否进下载候选池
    min_play: Mapped[int] = mapped_column(Integer, default=0)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=1440)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Updated when a scheduled or manual attempt is enqueued.  Failure backoff
    # uses this instead of last_run_at, which only advances on success.
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def with_comments(self) -> bool:
        """Read-only compatibility projection for legacy response consumers."""
        return self.comment_mode == "force"

    @with_comments.setter
    def with_comments(self, value: bool | None) -> None:
        self.comment_mode = "force" if value else "off"

class CrawlRun(Base):
    """一次关键词采集执行记录。"""

    __tablename__ = "crawl_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("crawl_task.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("platform_account.id", ondelete="SET NULL"), nullable=True, index=True
    )
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 同上：迁移建了索引，模型补齐，避免 create_all 与 alembic 两条路径分叉。
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="running")
    fetched: Mapped[int] = mapped_column(Integer, default=0)
    added: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(String(512), default="")


# ============================================================
# P6：分析
# ============================================================


class AnalysisResult(Base):
    """大模型分析结果（速览）：摘要 / 标签。

    深度「为什么火 + 怎么复刻」报告在 ``ViralBreakdown``，两者职责不重叠。
    """

    __tablename__ = "analysis_result"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("media_asset.id", ondelete="CASCADE"), unique=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str] = mapped_column(String(200), default="")
    routing: Mapped[dict] = mapped_column(JSON, default=dict)
    prompt_version: Mapped[str] = mapped_column(String(32), default="v1")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EmbeddingSpec(Base):
    """一次嵌入空间的完整身份：``(provider, model_key, dimensions)``。

    只按 ``model_key`` 认向量是不够的：同一个模型名在不同供应商、或同一供应商
    换了输出维度之后，向量空间并不兼容——把两批向量放一起算余弦会得到 0 分或
    噪声，而且旧实现维度不等时余弦返回 0.0，界面上看起来「搜到了但都是 0 分」。
    """

    __tablename__ = "embedding_spec"
    __table_args__ = (
        UniqueConstraint(
            "provider_id", "model_key", "dimensions", name="uq_embedding_spec_identity"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_provider.id", ondelete="SET NULL"), nullable=True
    )
    model_key: Mapped[str] = mapped_column(String(200))
    dimensions: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AssetEmbedding(Base):
    """一条素材的文字向量，供语义检索用。

    为什么不用 pgvector / sqlite-vec：本项目同时跑 PostgreSQL（NAS，生产）和
    SQLite（桌面版），而 pgvector 是需要单独安装的扩展、sqlite-vec 是第三方
    动态库，两者都没法在「同一份迁移 + 同一个二进制」里同时满足。素材量级
    （实测量 9266 条）下，把向量当 float32 二进制存进来、查询时用 numpy 算
    余弦相似度，单次查询是毫秒级——引入扩展换来的性能在这个规模上换不到体感，
    却会立刻制造「桌面版用不了」的分裂。向量维度不固定（各家 256/768/1024/
    1536 都有），所以维度单独存一列，查询时按维度过不同的 candidate 集合。

    ``content_hash`` 是建索引时的文字指纹：转录补上了、标题改了、或者换了
    嵌入模型，哈希都会变，据此判定「这条向量过期了」并重建，而不是让用户手动
    清库。``source_text_chars`` 只用于页面显示「这条向量覆盖了多少字」，排查
    「为什么搜不到」时第一眼看的就是它。
    """

    __tablename__ = "asset_embedding"
    __table_args__ = (
        UniqueConstraint("asset_id", "spec_id", name="uq_asset_embedding_asset_spec"),
        Index("ix_asset_embedding_spec_dim", "spec_id", "dim"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), index=True
    )
    # 向量所属的嵌入规格（供应商 + 型号 + 维度）。旧库迁移时按旧行回填；空值
    # 视为未索引，绝不参与查询打分。
    spec_id: Mapped[int | None] = mapped_column(
        ForeignKey("embedding_spec.id", ondelete="CASCADE"), nullable=True
    )
    # 展示/清索引用的冗余字段，与 spec 一致。
    model_key: Mapped[str] = mapped_column(String(200))
    provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_provider.id", ondelete="SET NULL"), nullable=True
    )
    dim: Mapped[int] = mapped_column(Integer)
    # float32 小端序拼接的原始字节。存二进制不存 JSON 数组：同样 1024 维，
    # JSON 是 4KB 级文本、解析要几十毫秒，二进制是 4KB 定长、numpy 直接零拷贝。
    vector: Mapped[bytes] = mapped_column(LargeBinary)
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    source_text_chars: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ============================================================
# P4：AI 接入
# ============================================================


class ApiKey(Base):
    """外部 AI/HTTP 客户端的 API Key。只存哈希，scope 控权。"""

    __tablename__ = "api_key"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    key_hash: Mapped[str] = mapped_column(String(128), index=True)
    prefix: Mapped[str] = mapped_column(String(16), default="")  # 展示用前缀，便于辨认
    scopes: Mapped[list] = mapped_column(JSON, default=list)  # ["read","operate","admin"]
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, default=60)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ApiCallLog(Base):
    """API Key 调用日志：审计 + 可吊销依据。"""

    __tablename__ = "api_call_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    tool: Mapped[str] = mapped_column(String(64))  # 工具名 / 路由
    params_summary: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(16), default="")  # ok / error / denied
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ApiRateWindow(Base):
    """Durable per-key, per-minute counter shared by API and worker processes.

    A sliding in-memory window reset on restart and was not shared between
    processes.  One row per ``(key_id, window_start)`` makes the check a single
    atomic UPSERT: the increment only succeeds while ``count < limit``.
    """

    __tablename__ = "api_rate_window"
    __table_args__ = (UniqueConstraint("key_id", "window_start", name="uq_api_rate_window_key_start"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key_id: Mapped[int] = mapped_column(ForeignKey("api_key.id", ondelete="CASCADE"), index=True)
    window_start: Mapped[datetime] = mapped_column(DateTime, index=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ============================================================
# P5+：评论富集
# ============================================================


class Comment(Base):
    """平台评论（一级）。本版仅抖音；comment_id 与 content_id 联合唯一保证重复抓取幂等。"""

    __tablename__ = "comment"
    __table_args__ = (UniqueConstraint("content_id", "comment_id", name="uq_comment_content_cid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[int] = mapped_column(ForeignKey("content_item.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    comment_id: Mapped[str] = mapped_column(String(64), index=True)
    parent_comment_id: Mapped[str] = mapped_column(String(64), default="0")
    user_id: Mapped[str] = mapped_column(String(64), default="")
    nickname: Mapped[str] = mapped_column(String(128), default="")
    avatar: Mapped[str] = mapped_column(String(512), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    like_count: Mapped[int] = mapped_column(BigInteger, default=0)
    ip_location: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CommentFetchState(Base):
    """评论抓取状态：一作品一行；用于「不重抓」，last_score 供未来增量刷新。"""

    __tablename__ = "comment_fetch_state"

    content_id: Mapped[int] = mapped_column(ForeignKey("content_item.id", ondelete="CASCADE"), primary_key=True)
    last_fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_score: Mapped[float] = mapped_column(Float, default=0)
    fetched_count: Mapped[int] = mapped_column(Integer, default=0)


# ============================================================
# P6：素材加工分档（视频理解）
# ============================================================


class VideoUnderstanding(Base):
    """高级档视频理解结果：一素材一行（asset_id 唯一）。"""

    __tablename__ = "video_understanding"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), unique=True, index=True
    )
    category: Mapped[str] = mapped_column(String(32), default="other")  # 判类枚举（或 other）
    category_confidence: Mapped[float] = mapped_column(Float, default=0)
    category_reason: Mapped[str] = mapped_column(String(512), default="")
    low_confidence: Mapped[bool] = mapped_column(Boolean, default=False)  # 置信度低于阈值，供人工复核（设计 §4）
    # 模型对「这份画面描述有多可信」的自评（0-1）。之前算出来就被丢弃，拆解因此
    # 无法区分「确实看清了」和「只是猜的」，只能一律当事实引用。
    # 外部回传没有提供置信度时存 NULL（未知），不要伪造 0 让拆解误以为「极低置信」。
    understanding_confidence: Mapped[float | None] = mapped_column(
        Float, nullable=True, default=None
    )
    # 这条素材的爆点靠哪路证据（words/reaction/visual）。品类路由据此切换
    # 提示词侧重与信号权重——「没有台词的跳舞视频」和「带货口播」不能用一套判据。
    evidence_class: Mapped[str] = mapped_column(String(16), default="words")
    # 客观视听信号（响度峰值/镜头切换/运动量）。信号是选段证据，不是模型产出，
    # 单独存便于复算与前端画时间轴。
    signals: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 由信号融合出的候选片段，含 drivers（靠哪路证据入选）。
    moments: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 长视频被切成几块、每块的原始时间范围（含重叠）。没有它无法解释
    # timeline 的偏移是怎么加回来的。
    chunk_count: Mapped[int] = mapped_column(Integer, default=1)
    chunk_plan: Mapped[list | None] = mapped_column(JSON, nullable=True)
    dimensions: Mapped[dict] = mapped_column(JSON, default=dict)  # 类型专属维度 → 值
    summary: Mapped[str] = mapped_column(Text, default="")
    timeline: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str] = mapped_column(String(200), default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)  # 含 video_tokens
    routing: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/doing/done/error
    error: Mapped[str] = mapped_column(String(512), default="")
    # 谁产出的、按哪版契约产出的。同一条素材可能先后走过内部/外部两条路径，不记就
    # 解释不了「这次的结论为什么和上次不一样」。为空表示本次改造前由平台内部产出。
    produced_by: Mapped[str] = mapped_column(String(64), default="")
    contract_version: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ============================================================
# P6：爆款拆解报告
# ============================================================


class ViralBreakdown(Base):
    """爆款拆解报告：一素材一行（asset_id 唯一）。

    LLM 只产出定性字段（verdict/sections/comment_insights），
    data_context 等数字由后端确定性计算后一并落库。
    """

    __tablename__ = "viral_breakdown"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), unique=True, index=True
    )
    score: Mapped[float] = mapped_column(Float, default=0)  # 0-100，LLM 评分
    verdict: Mapped[str] = mapped_column(Text, default="")  # 一句话结论：为什么火
    sections: Mapped[dict] = mapped_column(JSON, default=dict)  # 钩子/结构/节奏/文案/触发/CTA/复刻
    comment_insights: Mapped[dict] = mapped_column(JSON, default=dict)  # 评论洞察（主题/争议/提问）
    data_context: Mapped[dict] = mapped_column(JSON, default=dict)  # 确定性计算的互动上下文
    understanding_available: Mapped[bool] = mapped_column(Boolean, default=False)  # 是否复用了 L3 理解
    model: Mapped[str] = mapped_column(String(200), default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    routing: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/doing/done/error
    error: Mapped[str] = mapped_column(String(512), default="")
    # 谁产出了这份报告：``internal``（平台自己跑模型）/ ``external:<agent>``（外部
    # agent 回传）/ ``internal:fallback``（外部无人回传后平台兜底）。同一条素材
    # 可能先后经过两条路径，不记下来就无法解释「这次的结论为什么和上次不一样」。
    produced_by: Mapped[str] = mapped_column(String(64), default="")
    # 产出时使用的契约版本。外部执行方换版后，历史报告的可比性靠这个判断。
    contract_version: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BreakdownClaim(Base):
    """拆解认领租约：一素材一行（asset_id 唯一）。

    为什么独立成表而不是给 ``viral_breakdown.status`` 加状态：认领是**外部执行方**
    的租约（谁在做、做到什么时候），报告状态是**产物**的状态机。混在一起会让
    ``workflow_engine._result_exists`` / ``run_reconciler`` / 前端状态全部要认识
    一组外部概念，任一处漏改就会把「被认领」误判成「已完成」或「卡住」。

    ``lease_token`` 而不是只凭 ``asset_id``：A 的租约过期后 B 接手，A 迟到的回传
    不能覆盖 B 的结果。回传时 token 不匹配即 409。
    """

    __tablename__ = "breakdown_claim"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), unique=True, index=True
    )
    agent_name: Mapped[str] = mapped_column(String(120), default="")
    # 认领凭据（随机 token），回传/释放时必须匹配。不存明文之外的任何凭证。
    lease_token: Mapped[str] = mapped_column(String(64), default="")
    claimed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    lease_until: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    # 已被认领过几次（含接管）。超过 breakdown_max_attempts 后不再放给外部，
    # 由回收流程落成一个**可见**的 error，不允许静默卡在 pending。
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UnderstandingClaim(Base):
    """视频理解认领租约：一素材一行（asset_id 唯一）。

    与 :class:`BreakdownClaim` 同形同义（谁在做、租约到什么时候、被认领过几次），
    分开建表是因为两者的"待认领"集合由不同的判定点产生：拆解看 viral_breakdown 的
    状态，理解看 pipeline_step 是否停在 ``external``。共用一张表就得在列里加类型
    判别，反而让两边的查询都要多一个条件。

    索引必须在模型里声明，不能只写在迁移里——桌面端全新安装走 ``create_all``，
    只存在于迁移的索引会让新装用户缺索引（tests/test_sqlite_hardening.py 守着这条）。
    """

    __tablename__ = "understanding_claim"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), unique=True, index=True
    )
    agent_name: Mapped[str] = mapped_column(String(120), default="")
    # 认领凭据（随机 token）：A 的租约过期后 B 接手，A 迟到的回传不能覆盖 B 的结果。
    lease_token: Mapped[str] = mapped_column(String(64), default="")
    claimed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    lease_until: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ============================================================
# P7：模型接入与按工作分配
# ============================================================


class AiProvider(Base):
    """模型供应商实例。访问密钥只存 AES-GCM 密文。"""

    __tablename__ = "ai_provider"
    __table_args__ = (
        # 星算供应商按「星算账号身份」（邮箱归一化）唯一：多个星算账号各自一行，
        # 重复登录同一账号认领同一行。空身份（历史行/非星算）不参与约束。
        Index(
            "uq_ai_provider_xingsuan_external_account",
            "external_account_id",
            unique=True,
            postgresql_where=text(
                "preset_key = 'xingsuan' AND external_account_id <> ''"
            ),
            sqlite_where=text(
                "preset_key = 'xingsuan' AND external_account_id <> ''"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    preset_key: Mapped[str] = mapped_column(String(64), default="custom")
    # 外部账号身份（星算=登录邮箱归一化）。preset_key='xingsuan' 时按它认领供应商，
    # 不再按 base_url 认领（避免接管用户自建的 custom 供应商，ACC10）。
    external_account_id: Mapped[str] = mapped_column(
        String(255), default="", server_default=""
    )
    protocol: Mapped[str] = mapped_column(String(32), default="openai")  # openai/anthropic/gemini
    base_url: Mapped[str] = mapped_column(String(512))
    credential_source: Mapped[str] = mapped_column(String(16), default="api_key")
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    config_revision: Mapped[int] = mapped_column(Integer, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_status: Mapped[str] = mapped_column(String(16), default="")
    last_test_error: Mapped[str] = mapped_column(Text, default="")
    # 余额与延迟：都只做**手动刷新**（点数字才打一次网），平时展示上次结果。
    # 可空 = 从未刷新过，前端显示「—」；0 会被误读成真实值，所以不用 0 兜底。
    balance_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    balance_error: Mapped[str] = mapped_column(String(200), default="")
    balance_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_error: Mapped[str] = mapped_column(String(200), default="")
    latency_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AiModel(Base):
    """已导入模型及其实测能力。"""

    __tablename__ = "ai_model"
    __table_args__ = (UniqueConstraint("provider_id", "model_key", name="uq_ai_model_provider_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(
        ForeignKey("ai_provider.id", ondelete="CASCADE"), index=True
    )
    model_key: Mapped[str] = mapped_column(String(200))
    display_name: Mapped[str] = mapped_column(String(200), default="")
    import_source: Mapped[str] = mapped_column(String(16), default="discovered")
    # 模型级协议覆盖：NULL = 继承供应商协议。protocol_source 记录来源
    # （inherit 未判定 / auto 后端实测判定 / manual 用户指定，manual 不被自动覆盖）。
    protocol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    protocol_source: Mapped[str] = mapped_column(String(16), default="inherit")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    probe_status: Mapped[str] = mapped_column(String(16), default="untested")
    probe_error: Mapped[str] = mapped_column(Text, default="")
    probe_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    probed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ModelAssignment(Base):
    """固定工作槽位的主备模型，以及「用户显式留空」这份选择本身。"""

    __tablename__ = "model_assignment"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_type: Mapped[str] = mapped_column(String(48), unique=True)
    primary_model_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_model.id", ondelete="SET NULL"), nullable=True
    )
    fallback_model_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_model.id", ondelete="SET NULL"), nullable=True
    )
    auto_configured: Mapped[bool] = mapped_column(Boolean, default=False)
    legacy_pending_validation: Mapped[bool] = mapped_column(Boolean, default=False)
    # 用户点过「留空」。没有这一列时，「主动选择不运行」与「还没顾上配」在库里
    # 完全一样（都是 primary_model_id 为空），于是自动推荐/星算自动配置会把用户
    # 明确不要的模型又填回去。留空**必须**能被记住，否则它就不是一个选择。
    left_empty: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ModelCallAttempt(Base):
    """每次真实模型调用一行；审计独立于业务事务。"""

    __tablename__ = "model_call_attempt"
    __table_args__ = (
        Index("ix_model_call_attempt_group", "attempt_group_id"),
        Index("ix_model_call_attempt_work_created", "work_type", "created_at"),
        Index("ix_model_call_attempt_asset_created", "asset_id", "created_at"),
        Index("ix_model_call_attempt_model_created", "model_id", "created_at"),
        Index("ix_model_call_attempt_recovery", "status", "finished_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_group_id: Mapped[str] = mapped_column(String(64))
    work_type: Mapped[str] = mapped_column(String(48))
    operation: Mapped[str] = mapped_column(String(48))
    asset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    role: Mapped[str] = mapped_column(String(16))
    provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_provider.id", ondelete="SET NULL"), nullable=True
    )
    provider_name: Mapped[str] = mapped_column(String(120), default="")
    model_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_model.id", ondelete="SET NULL"), nullable=True
    )
    model_key: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(16), default="running")
    error_class: Mapped[str] = mapped_column(String(32), default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    request_meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ============================================================
# 架构地基：创作者 / 原始数据 / 任务日志
# ============================================================


class CreatorProfile(Base):
    """创作者实体：对标账号分析、涨粉追踪、作者主页信息的落点。

    抓取/同步时按 `(platform, author_id)` upsert；`follower_count` 存当前值供趋势参考。
    """

    __tablename__ = "creator_profile"
    __table_args__ = (
        UniqueConstraint("platform", "author_id", name="uq_creator_profile_platform_author"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)  # bilibili/douyin/xhs/...
    author_id: Mapped[str] = mapped_column(String(128))  # 平台侧作者ID
    author_name: Mapped[str] = mapped_column(String(128), default="")
    avatar: Mapped[str] = mapped_column(String(512), default="")
    bio: Mapped[str] = mapped_column(Text, default="")
    follower_count: Mapped[int] = mapped_column(BigInteger, default=0)
    following_count: Mapped[int] = mapped_column(BigInteger, default=0)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    homepage_url: Mapped[str] = mapped_column(String(512), default="")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    raw: Mapped[dict] = mapped_column(JSON, default=dict)  # 原始作者信息快照
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class RawPayload(Base):
    """原始数据留存：平台一改版，抓到的原始 JSON 还在，可回溯、可重解析。"""

    __tablename__ = "raw_payload"
    __table_args__ = (Index("ix_raw_payload_platform_external_id", "platform", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    source: Mapped[str] = mapped_column(String(16))  # crawl/sync/import/subscription
    external_id: Mapped[str] = mapped_column(String(128), index=True)  # 平台侧内容ID
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    content_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_item.id", ondelete="CASCADE"), nullable=True
    )
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TaskLog(Base):
    """结构化任务事件流：为 /api/events/stream（SSE）与排障打地基。"""

    __tablename__ = "task_log"
    __table_args__ = (Index("ix_task_log_job_type_created_at", "job_type", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_queue.id", ondelete="SET NULL"), nullable=True
    )
    job_type: Mapped[str] = mapped_column(String(32))  # download/transcribe/analyze/sync/crawl
    level: Mapped[str] = mapped_column(String(8), default="info")  # info/warn/error
    message: Mapped[str] = mapped_column(String(512), default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    actor: Mapped[str] = mapped_column(String(64), default="worker")  # worker/scheduler/api
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class EventOutbox(Base):
    """Durable cross-process event stream for SSE.

    Worker and API run in different processes, so an in-memory asyncio queue can
    never carry worker progress to the browser.  Events are committed here and
    the API polls by id; ``id`` is also the SSE ``Last-Event-ID`` cursor.
    """

    __tablename__ = "event_outbox"
    __table_args__ = (
        Index("ix_event_outbox_created_at", "created_at"),
        Index("ix_event_outbox_event_id", "event", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Alert(Base):
    """Actionable operational alert with dedupe, acknowledgement and recovery."""

    __tablename__ = "alert"
    __table_args__ = (
        UniqueConstraint("dedup_key", name="uq_alert_dedup_key"),
        Index("ix_alert_status_created_at", "status", "created_at"),
        Index("ix_alert_job_id_status", "job_id", "status"),
        # 业务键：同一实体同一规则只保留一条未关闭告警（active/acknowledged）。
        # 关掉后再次发生会重新打开同一条（见 alerts._upsert），确认不是永久静音。
        Index(
            "uq_alert_active_business_key",
            "kind",
            "entity_type",
            "entity_id",
            unique=True,
            postgresql_where=text(
                "status IN ('active', 'acknowledged') AND entity_type IS NOT NULL"
            ),
            sqlite_where=text(
                "status IN ('active', 'acknowledged') AND entity_type IS NOT NULL"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)  # job_failed / job_stale
    dedup_key: Mapped[str] = mapped_column(String(160))
    # 业务归属：("asset", "123") / ("subscription", "4") / ("job", "99")…
    # 旧告警迁移时 job-failed/stale:{job_id} 回填为 ("job", job_id)。
    entity_type: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    severity: Mapped[str] = mapped_column(String(8), default="warning")  # warning/error
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)  # active/acknowledged/resolved
    title: Mapped[str] = mapped_column(String(160), default="")
    message: Mapped[str] = mapped_column(String(512), default="")
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_queue.id", ondelete="SET NULL"), nullable=True, index=True
    )
    job_type: Mapped[str] = mapped_column(String(32), default="")
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class DeletionAudit(Base):
    """素材删除审计：谁、何时、为何删除哪条素材；Agent 删除必须有此记录。"""

    __tablename__ = "deletion_audit"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(Integer, index=True)
    content_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(64), default="admin")
    reason: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/completed/failed
    error: Mapped[str] = mapped_column(String(512), default="")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RateLimitBucket(Base):
    """跨进程共享令牌桶（搜索风控底座用）。

    原 ``app.core.rate_limit`` 是进程内桶，API / worker 多进程会各自乘以进程数。
    这里把搜索预算落到 DB，按 ``key``（平台全局桶 / 账号桶）存剩余令牌与更新时间。
    """

    __tablename__ = "rate_limit_bucket"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    tokens: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class SearchInflight(Base):
    """跨进程 single-flight 占位：同 key 只允许一个请求真正打上游。"""

    __tablename__ = "search_inflight"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class FetchCache(Base):
    """通用抓取缓存：把平台读操作的结果按 TTL 缓存，避免频繁拉取触发风控。

    用途：关注列表 / 博主统计 / 博主投稿列表；以及 ``cooldown:*`` 键记录风控冷却。
    """

    __tablename__ = "fetch_cache"

    key: Mapped[str] = mapped_column(String(256), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class KnowledgeExport(Base):
    """按密钥隔离的导出批次。id 作为单调版本，清理历史后也不能复用。"""

    __tablename__ = "knowledge_export"
    __table_args__ = (
        UniqueConstraint("owner", "request_id"),
        {"sqlite_autoincrement": True},
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[str] = mapped_column(String(64))
    token: Mapped[str] = mapped_column(String(32), unique=True)
    base_token: Mapped[str | None] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(32))
    ceiling: Mapped[int] = mapped_column(BigInteger)
    cursor: Mapped[int] = mapped_column(BigInteger, default=0)
    scanned: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    job_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="building")
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class KnowledgeEntry(Base):
    __tablename__ = "knowledge_entry"
    export_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_export.id", ondelete="CASCADE"), primary_key=True
    )
    asset_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sha256: Mapped[str | None] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer, default=0)
    metrics: Mapped[dict | None] = mapped_column(JSON)
    kind: Mapped[str] = mapped_column(String(16))
    body: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    stamp: Mapped[str | None] = mapped_column(String(36))
    error_code: Mapped[str | None] = mapped_column(String(48))


class KnowledgeChange(Base):
    __tablename__ = "knowledge_change"
    asset_id: Mapped[int] = mapped_column(
        ForeignKey("media_asset.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    stamp: Mapped[str] = mapped_column(String(36))


class KnowledgePair(Base):
    """一次性配对码：管理员生成，星算侧凭码换一个 knowledge 只读密钥。"""

    __tablename__ = "knowledge_pair"
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    key_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ============================================================
# 博主蒸馏（视频轨 / 文章轨）
# ============================================================


class CreatorDistillRun(Base):
    """一次「蒸馏该博主」运行：一个 (platform, author_id, track) 同时只能有一个活动 run。

    两轨共享这一张运行表与阶段/进度/报告外壳，轨道内部逻辑（契约、测量、卡片表、
    任务类型）各自独立。``corpus`` 保存语料盘点（纳入/排除作品与原因、窗口、指纹），
    ``report`` 保存最终结构化报告，``validation`` 保存校验问题清单与是否用过修复。
    """

    __tablename__ = "creator_distill_run"
    __table_args__ = (
        Index(
            "uq_creator_distill_active",
            "platform",
            "author_id",
            "track",
            unique=True,
            postgresql_where=text("status IN ('waiting', 'queued', 'running')"),
            sqlite_where=text("status IN ('waiting', 'queued', 'running')"),
        ),
        Index(
            "ix_creator_distill_run_lookup",
            "platform",
            "author_id",
            "track",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    author_id: Mapped[str] = mapped_column(String(128))
    author_name: Mapped[str] = mapped_column(String(128), default="")
    track: Mapped[str] = mapped_column(String(16))  # video / article
    # waiting/queued/running/done/error/cancelled
    status: Mapped[str] = mapped_column(String(24), default="waiting", index=True)
    stage: Mapped[str] = mapped_column(String(32), default="")  # supplement/craft/card/cluster/pillar/global/repair/done
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    corpus: Mapped[dict] = mapped_column(JSON, default=dict)
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    report: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    validation: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    contract_version: Mapped[str] = mapped_column(String(32), default="")
    produced_by: Mapped[str] = mapped_column(String(32), default="platform")
    corpus_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    parent_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prior_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class VideoCraftAnalysis(Base):
    """视频轨的确定性测量 + 九层视听工艺拆解：一条素材一行（asset_id 唯一）。

    按 ``source_hash`` 缓存：视频文件/转录/契约/镜头检测配置任一变化才重跑。
    """

    __tablename__ = "video_craft_analysis"
    __table_args__ = (Index("uq_video_craft_analysis_asset_id", "asset_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(Integer)
    content_id: Mapped[int] = mapped_column(Integer, index=True)
    contract_version: Mapped[str] = mapped_column(String(32), default="")
    source_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    measurements: Mapped[dict] = mapped_column(JSON, default=dict)
    craft: Mapped[dict] = mapped_column(JSON, default=dict)
    shot_count: Mapped[int] = mapped_column(Integer, default=0)
    duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/done/error
    error: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    routing: Mapped[dict] = mapped_column(JSON, default=dict)
    produced_by: Mapped[str] = mapped_column(String(32), default="platform")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CreatorVideoCard(Base):
    """单条视频的结构化卡片（卡片阶段产物，供汇总成栏目/全局方法论）。"""

    __tablename__ = "creator_video_card"
    __table_args__ = (Index("uq_creator_video_card_content_id", "content_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[int] = mapped_column(Integer)
    asset_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    platform: Mapped[str] = mapped_column(String(32), default="")
    author_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    source_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/done/error
    error: Mapped[str] = mapped_column(Text, default="")
    card: Mapped[dict] = mapped_column(JSON, default=dict)
    model: Mapped[str] = mapped_column(String(128), default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    contract_version: Mapped[str] = mapped_column(String(32), default="")
    produced_by: Mapped[str] = mapped_column(String(32), default="platform")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CreatorArticleCard(Base):
    """单篇公众号文章的结构化卡片（含确定性 HTML/文本测量）。"""

    __tablename__ = "creator_article_card"
    __table_args__ = (Index("uq_creator_article_card_content_id", "content_id", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[int] = mapped_column(Integer)
    platform: Mapped[str] = mapped_column(String(32), default="")
    author_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    source_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/done/error
    error: Mapped[str] = mapped_column(Text, default="")
    measurements: Mapped[dict] = mapped_column(JSON, default=dict)
    card: Mapped[dict] = mapped_column(JSON, default=dict)
    model: Mapped[str] = mapped_column(String(128), default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    contract_version: Mapped[str] = mapped_column(String(32), default="")
    produced_by: Mapped[str] = mapped_column(String(32), default="platform")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CreatorDistillPublication(Base):
    """已发布到知识库的博主蒸馏报告：一个 ``(平台, 作者键, 轨道)`` 一行。

    ``id`` 决定知识库里的稳定条目标识 ``distill{id}``：同一博主重跑蒸馏只更新
    ``latest_run_id``，条目标识不变，接收端因此能按增量拿到新版报告；即使历史
    run 被清理也不会让条目「换号」。``latest_run_id`` 指向最新一次完成的运行。
    """

    __tablename__ = "creator_distill_publication"
    __table_args__ = (
        UniqueConstraint(
            "platform",
            "author_id",
            "track",
            name="uq_creator_distill_publication_key",
        ),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32))
    author_id: Mapped[str] = mapped_column(String(128))
    author_name: Mapped[str] = mapped_column(String(128), default="")
    track: Mapped[str] = mapped_column(String(16))  # video / article
    latest_run_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
