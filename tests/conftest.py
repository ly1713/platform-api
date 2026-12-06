"""pytest 共享夹具。

目标：`uv run pytest` 裸跑必绿——不依赖本机 PostgreSQL，也不读写真实 data/。
做法：
- 在导入任何 app.* 之前把 PLATFORM_DATABASE_URL 指到临时 SQLite 文件，
  避免模块级 engine（app.db.engine 在 import 时创建）连生产 PG。
- 每个测试用独立的内存 SQLite + 依赖覆盖，互不污染。
"""

import base64
import os
import tempfile

# 必须早于 app.config / app.db 的 import
os.environ["PLATFORM_DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(prefix="platform-test-"), "test.db"
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402


def _fresh_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


# ---------------------------------------------------------------- 网络隔离
# 测试必须离线：曾出现过 followings 富化静默走真实 B站接口、把线上粉丝数
# 写进断言的情况（结果随机、还依赖外网）。这里在 socket 层直接掐断，
# 任何漏网的联网都会立刻报错，而不是安静地拿到真实数据。
@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    import socket

    class _Blocked(RuntimeError):
        pass

    def _deny(*args, **kwargs):
        raise _Blocked("测试禁止真实网络访问：请 mock httpx/适配器，不要连外网")

    # 只拦"对外连接"，放行本地回环（TestClient 用的是 ASGI 直连，不走 socket）
    monkeypatch.setattr(socket.socket, "connect", _deny, raising=False)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny, raising=False)
    monkeypatch.setattr(socket, "create_connection", _deny, raising=False)

    # 平台出站限速在测试里必须关掉：限速是**生产**风控措施（默认 12 次/分钟，
    # 即每次最多等 5 秒），测试既不该为此变慢，也不该依赖真实 pacing 时序。
    # 单独验证限速行为本身时用 tests/test_rate_limit.py（它自己临时 enable）。
    from app.core import rate_limit

    rate_limit.disable()
    # 翻页间隔同理：生产必须慢（风控），测试必须快。全局清零，避免每个测试文件
    # 各自 monkeypatch _PAGE_DELAY_RANGE 而漏掉新平台。
    from app.modules import bilibili as _bili, douyin as _dy

    monkeypatch.setattr(_bili, "_PAGE_DELAY_RANGE", (0.0, 0.0), raising=False)
    monkeypatch.setattr(_dy, "_PAGE_DELAY_RANGE", (0.0, 0.0), raising=False)
    # 下载间隔同理（生产保守档 4~10s）：测试里清零，否则每条 download 用例白等。
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "download_min_gap_seconds", 0.0, raising=False)
    monkeypatch.setattr(_settings, "download_jitter_seconds", 0.0, raising=False)
    yield
    rate_limit.enable()


@pytest.fixture()
def _db_env(monkeypatch):
    """随机密钥 + 重置加密单例，保证测试之间不串。"""
    monkeypatch.setenv("PLATFORM_CREDENTIAL_ENC_KEY", _fresh_key())
    import app.config as config

    config.settings.credential_enc_key = _fresh_key()
    import app.core.crypto as crypto

    crypto._key = None


def _memory_engine():
    return create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )


@pytest.fixture()
def _engine(_db_env):
    """单个内存 SQLite 引擎：session 与 client 共享，才能跨两者断言。"""
    engine = _memory_engine()
    import app.models  # noqa: F401  注册全部模型
    from app.db import Base

    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def session(_engine):
    """已建全部表的内存 SQLite 会话（与 client 同一库）。"""
    TestSession = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    db = TestSession()
    try:
        yield db
    finally:
        db.close()


def seed_usable_models(
    db, work_types=("video_understanding", "cover_classify", "text_analysis")
):
    """给这些工作类型配上「现在真的能用」的主模型。

    入队前会先判定槽位是否可用（见 ``understand_dispatch`` 与 ``workflow_engine``
    的模型槽位闸门）：未配置时步骤会被标成 ``skipped`` 而不是入队。所以任何
    **断言加工真的跑起来了**的测试都必须先调这个函数——否则它测的是"跳过"路径，
    断言会莫名其妙地失败。

    默认值包含 ``text_analysis``：``analyze`` 与 ``breakdown`` 都依赖它，少了它
    这两个步骤现在会被跳过（它们是「可留空」的，留空即不运行）。
    """
    from app.core.crypto import encrypt_credential
    from app.models import AiModel, AiProvider, ModelAssignment
    from app.services.model_probe import _PROBE_VERSION

    provider = AiProvider(
        name="test-provider",
        preset_key="custom",
        protocol="openai",
        base_url="https://api.example.com/v1",
        # 必须是 dict：_provider_api_key 从解出来的 payload 里取 "api_key"。
        api_key_encrypted=encrypt_credential({"api_key": "sk-test"}),
        enabled=True,
        config_revision=1,
    )
    db.add(provider)
    db.flush()
    # 能力项必须带上 config_revision 与 probe_version，否则 capabilities_of 会把它们
    # 判成 stale（供应商连接变更 / 探针升级），模型看起来"分配了但不可用"。
    def cap(**extra):
        return {
            "value": True,
            "source": "probe",
            "config_revision": 1,
            "probe_version": _PROBE_VERSION,
            **extra,
        }

    caps = {
        "text": cap(),
        "json": cap(),
        "image": cap(),
        "video": cap(transport="openai_video_url"),
    }
    model = AiModel(provider_id=provider.id, model_key="test-model", capabilities=caps)
    db.add(model)
    db.flush()
    for work_type in work_types:
        db.add(ModelAssignment(work_type=work_type, primary_model_id=model.id))
    db.commit()
    return model


@pytest.fixture()
def _app_with_overrides(_db_env, _engine, monkeypatch):
    """把 app 的 get_db 覆盖到独立内存库；关闭调度器与 init_db 连库。"""
    TestSession = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)

    import app.db as db_mod
    import app.main as main_mod

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    # main.py 用 from ... import 直接绑定了这些名字，需同时打补丁
    monkeypatch.setattr(main_mod, "init_db", lambda: None)
    import app.services.legacy_llm_migration as legacy_mod

    monkeypatch.setattr(legacy_mod, "bootstrap_legacy_llm", lambda: None)
    monkeypatch.setattr(main_mod, "start_scheduler", lambda: None)
    monkeypatch.setattr(main_mod, "stop_scheduler", lambda: None)
    main_mod.app.dependency_overrides[db_mod.get_db] = override_get_db
    yield main_mod.app
    main_mod.app.dependency_overrides.clear()


@pytest.fixture()
def anon_client(_app_with_overrides):
    """未登录客户端（验证 401）。"""
    with TestClient(_app_with_overrides) as c:
        yield c


@pytest.fixture()
def client(_app_with_overrides):
    """已初始化管理员并带 token 的客户端。"""
    with TestClient(_app_with_overrides) as c:
        r = c.post("/api/auth/setup", json={"password": "test1234"})
        assert r.status_code == 200, r.text
        c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
        yield c
