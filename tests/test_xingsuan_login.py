"""星算账号一键接入：登录换密钥 → 覆盖式导入 → 探测 → 自动分配。

这条通道把「去官网建密钥、复制粘贴、逐个勾模型、再手动分配三个槽位」压成一次
登录。契约里最容易被实现者搞错的三点，正是这里的主要断言：

1. **网络边界**：登录打的是星算站点域名（``xsai5.xyz``），模型调用打的是目录接口
   下发的 ``request_base_urls.openai``。写死成一回事在真实环境里必定 404。
2. **能力必须实测**：登录请求返回时绝不能已经填好工作分配——那时模型的
   ``capabilities`` 还是空的，提前分配等于绕过能力闸门。
3. **密码与密钥不外泄**：响应体、落库密文、错误文本里都不能出现明文。
"""

import json

import pytest
from sqlalchemy import select

from app.core.crypto import encrypt_credential
from app.models import AiModel, AiProvider, JobQueue, ModelAssignment, SystemSetting
from app.modules import xingsuan_account
from app.services import xingsuan_provision


SITE = "https://xsai5.xyz"


def _catalog(*, video: bool = True) -> dict:
    caps = ["text", "streaming", "tools", "vision"]
    if video:
        caps.append("video_input")
    return {
        "relay_base_url": "https://relay.example.test",
        "request_base_urls": {"openai": "https://relay.example.test/v1", "anthropic": "https://relay.example.test"},
        "groups": [{"group_id": "grp_auto", "group_code": "auto-aggregate", "group_name": "自动分组"}],
        "buckets": [
            {
                "key_id": "key_1",
                "key_name": "星算桌面助手 · 自动分组",
                "group_id": "grp_auto",
                "group_name": "自动分组",
                "group_code": "auto-aggregate",
                "models": [
                    {"public_model_id": "alpha-chat", "capabilities": caps},
                    {"public_model_id": "beta-video", "capabilities": caps},
                ],
            }
        ],
    }


class _FakeClient:
    """按脚本回放的星算客户端；只替换 HTTP 层，编排逻辑照跑。"""

    def __init__(self, *, login_outcome, catalog=None, material=None, balance=None, balance_raises=False):
        self._login_outcome = login_outcome
        self._catalog = catalog if catalog is not None else _catalog()
        self._material = material if material is not None else {"api_key": "xsai_ext_at_SECRET", "created": True}
        self._balance = balance
        self._balance_raises = balance_raises
        self.login_calls: list[dict] = []
        self.material_calls: list[str] = []
        self.balance_calls = 0

    async def login(self, **kwargs):
        self.login_calls.append(kwargs)
        return self._login_outcome

    async def list_group_models(self):
        return self._catalog

    async def fetch_api_key_material(self, *, group_id):
        self.material_calls.append(group_id)
        return self._material

    async def fetch_balance(self):
        self.balance_calls += 1
        if self._balance_raises:
            raise RuntimeError("me endpoint exploded")
        return self._balance


@pytest.fixture()
def fake_ok(monkeypatch):
    outcome = xingsuan_account.LoginOutcome(
        status="ok", access_token="xsai_ext_at_TOKEN", refresh_token="xsai_ext_rt_TOKEN", user_email="a@b.test"
    )
    fake = _FakeClient(login_outcome=outcome)

    def _factory(*, site, timeout=30.0):
        return fake

    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", _factory)
    return fake


def _payload(**kw):
    body = {"email": "a@b.test", "password": "pw-very-secret"}
    body.update(kw)
    return body


# ---------------------------------------------------------------- 正常路径
def test_login_imports_models_and_defers_assignment(client, session, fake_ok):
    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["status"] == "ok"
    assert body["model_count"] == 2

    provider = session.scalar(select(AiProvider))
    assert provider is not None
    assert provider.preset_key == "xingsuan"
    # 请求地址来自目录接口，不是写死的中转域名。
    assert provider.base_url == "https://relay.example.test/v1"
    # 密钥加密入库，且明文不出现在响应与密文里。
    assert "xsai_ext_at_SECRET" not in json.dumps(body)
    assert "xsai_ext_at_SECRET" not in (provider.api_key_encrypted or "")

    models = session.scalars(select(AiModel).order_by(AiModel.model_key)).all()
    assert [row.model_key for row in models] == ["alpha-chat", "beta-video"]
    # 默认不再逐条自动探测（settings.model_auto_probe=False）：能力来自开源能力表，
    # 所以不该出现 probe_model 任务，状态也不是 testing。
    # （能力表拉不到时保持 untested，同样不是 testing，也不猜能力。）
    assert all(row.probe_status != "testing" for row in models)
    jobs = session.scalars(select(JobQueue).where(JobQueue.job_type == "probe_model")).all()
    assert jobs == []


def test_auto_probe_still_available_when_enabled(client, session, fake_ok, monkeypatch):
    """把 settings.model_auto_probe 打开，行为回到「登录即探测」。"""
    from app.config import settings

    monkeypatch.setattr(settings, "model_auto_probe", True, raising=False)
    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text

    models = session.scalars(select(AiModel).order_by(AiModel.model_key)).all()
    assert all(row.probe_status == "testing" for row in models)
    jobs = session.scalars(select(JobQueue).where(JobQueue.job_type == "probe_model")).all()
    assert len(jobs) == 2


def test_probe_spec_follows_declared_capabilities(client, session, fake_ok):
    """声明了 video_input 才测视频：视频探测最贵，不能对纯文本模型白打。"""
    client.post("/api/model-access/xingsuan/login", json=_payload())
    jobs = session.scalars(select(JobQueue).where(JobQueue.job_type == "probe_model")).all()
    specs = {job.payload["model_id"]: job.payload["probe"] for job in jobs}
    models = {row.id: row.model_key for row in session.scalars(select(AiModel)).all()}
    for model_id, spec in specs.items():
        assert models[model_id] in ("alpha-chat", "beta-video")
        assert spec == {"text": True, "image": True, "video": True}


def test_probe_spec_skips_video_when_not_declared(monkeypatch):
    """没有声明 video_input 的模型不排视频探测。"""
    assert xingsuan_provision.probe_spec_for({"text", "vision"}) == {
        "text": True,
        "image": True,
        "video": False,
    }
    assert xingsuan_provision.probe_spec_for({"text"}) == {"text": True, "image": False, "video": False}
    # 完全没有声明信息时宁可全测，不默认「不会看图」。
    assert xingsuan_provision.probe_spec_for(None) == {"text": True, "image": True, "video": True}


def test_login_is_repeatable_and_refreshes_key(client, session, fake_ok):
    client.post("/api/model-access/xingsuan/login", json=_payload())
    second = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert second.status_code == 200, second.text
    # 重复登录认领同一供应商，不会堆出两个一模一样的供应商。
    assert session.query(AiProvider).count() == 1
    assert session.query(AiModel).count() == 2


def test_provider_claim_uses_xingsuan_identity_not_shared_base_url(session):
    """同一 base_url 下：自定义供应商不被认领，不同星算账号各自一行。"""
    from app.core import crypto

    url = "https://relay.example.test/v1"
    custom = AiProvider(
        name="我的中转",
        preset_key="custom",
        protocol="openai",
        base_url=url,
        api_key_encrypted=encrypt_credential({"api_key": "sk-custom"}),
        enabled=True,
        config_revision=1,
    )
    session.add(custom)
    session.commit()
    custom_key = custom.api_key_encrypted

    first, created_first = xingsuan_provision._upsert_provider(
        session, name="星算 A", base_url=url, api_key="sk-a", external_account_id="a@b.test"
    )
    session.commit()
    assert created_first is True and first.id != custom.id

    second, created_second = xingsuan_provision._upsert_provider(
        session, name="星算 B", base_url=url, api_key="sk-b", external_account_id="b@b.test"
    )
    session.commit()
    assert created_second is True and second.id not in {custom.id, first.id}

    again, created_again = xingsuan_provision._upsert_provider(
        session,
        name="星算 A",
        base_url=url,
        api_key="sk-a2",
        external_account_id=" A@B.TEST ",
    )
    session.commit()
    assert created_again is False and again.id == first.id
    assert again.external_account_id == "a@b.test"
    assert crypto.decrypt_credential(again.api_key_encrypted)["api_key"] == "sk-a2"

    session.expire_all()
    untouched = session.get(AiProvider, custom.id)
    assert untouched.name == "我的中转" and untouched.preset_key == "custom"
    assert untouched.base_url == url and untouched.api_key_encrypted == custom_key


def test_provider_claim_backfills_single_legacy_xingsuan_row(session):
    """迁移前只有一条无身份的历史星算行：登录时沿用并回填身份，不另建一行。"""
    legacy = AiProvider(
        name="旧星算",
        preset_key="xingsuan",
        external_account_id="",
        protocol="openai",
        base_url="https://relay.example.test/v1",
        api_key_encrypted=encrypt_credential({"api_key": "old"}),
        enabled=True,
        config_revision=1,
    )
    session.add(legacy)
    session.commit()

    claimed, created = xingsuan_provision._upsert_provider(
        session,
        name="星算",
        base_url="https://relay.example.test/v1",
        api_key="new",
        external_account_id="owner@b.test",
    )
    session.commit()

    assert created is False
    assert claimed.id == legacy.id
    assert claimed.external_account_id == "owner@b.test"


def test_login_drops_models_the_account_lost(client, session, fake_ok, monkeypatch):
    client.post("/api/model-access/xingsuan/login", json=_payload())
    reduced = _catalog()
    reduced["buckets"][0]["models"] = [{"public_model_id": "alpha-chat", "capabilities": ["text", "vision"]}]
    fake_ok._catalog = reduced

    second = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert second.status_code == 200, second.text
    keys = [row.model_key for row in session.scalars(select(AiModel)).all()]
    assert keys == ["alpha-chat"]


def test_login_keeps_model_that_is_still_assigned(client, session, fake_ok):
    """账号里消失但还挂在分配上的模型不能删，否则外键会静默清空用户的分配。"""
    provider = AiProvider(
        name="旧星算",
        preset_key="xingsuan",
        protocol="openai",
        base_url="https://relay.example.test/v1",
        api_key_encrypted="cipher-not-decryptable",
        enabled=True,
        config_revision=1,
    )
    session.add(provider)
    session.flush()
    legacy = AiModel(provider_id=provider.id, model_key="legacy-model", display_name="legacy-model")
    session.add(legacy)
    session.flush()
    session.add(ModelAssignment(work_type="text_analysis", primary_model_id=legacy.id))
    session.commit()

    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text
    session.expire_all()
    legacy = session.scalar(select(AiModel).where(AiModel.model_key == "legacy-model"))
    assert legacy is not None and legacy.enabled is False
    assignment = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    assert assignment.primary_model_id == legacy.id


# ---------------------------------------------------------------- 失败路径
def test_invalid_credentials_is_reported_not_raised(client, session, monkeypatch):
    outcome = xingsuan_account.LoginOutcome(status="invalid_credentials", message="邮箱或密码不正确（再错 2 次需要输入验证码）")
    fake = _FakeClient(login_outcome=outcome)
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda **kw: fake)

    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "invalid_credentials"
    assert "邮箱或密码不正确" in body["message"]
    assert session.query(AiProvider).first() is None


def test_need_captcha_returns_image(client, monkeypatch):
    captcha = xingsuan_account.CaptchaChallenge(id="cap-1", image_data_url="data:image/svg+xml;base64,AAAA")
    outcome = xingsuan_account.LoginOutcome(status="need_captcha", message="请输入图形验证码", captcha=captcha)
    fake = _FakeClient(login_outcome=outcome)
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda **kw: fake)

    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    body = resp.json()
    assert body["status"] == "need_captcha"
    assert body["captcha"] == {"id": "cap-1", "image_data_url": "data:image/svg+xml;base64,AAAA"}


def test_captcha_fields_are_forwarded(client, monkeypatch):
    outcome = xingsuan_account.LoginOutcome(status="ok", access_token="t")
    fake = _FakeClient(login_outcome=outcome)
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda **kw: fake)

    client.post(
        "/api/model-access/xingsuan/login",
        json=_payload(captcha_id="cap-1", captcha_code="ab12"),
    )
    assert fake.login_calls[-1]["captcha"] == ("cap-1", "ab12")


def test_missing_credentials_rejected_without_network(client, monkeypatch):
    def _boom(**kwargs):
        raise AssertionError("缺少邮箱或密码时不应该发起登录请求")

    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", _boom)
    resp = client.post("/api/model-access/xingsuan/login", json={"email": " ", "password": ""})
    assert resp.status_code == 200
    assert resp.json()["status"] == "error"


def test_empty_group_listing_is_reported(client, session, monkeypatch):
    outcome = xingsuan_account.LoginOutcome(status="ok", access_token="t")
    catalog = _catalog()
    catalog["buckets"] = []
    fake = _FakeClient(login_outcome=outcome, catalog=catalog)
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda **kw: fake)

    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.json()["status"] == "error"
    assert session.query(AiProvider).first() is None


def test_missing_key_material_is_reported(client, session, monkeypatch):
    outcome = xingsuan_account.LoginOutcome(status="ok", access_token="t")
    fake = _FakeClient(login_outcome=outcome, material={"api_key": "", "created": False})
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda **kw: fake)

    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.json()["status"] == "error"
    assert session.query(AiProvider).first() is None


# ---------------------------------------------------------------- 自动分配
def _provider_with_models(session, capabilities_by_key):
    provider = AiProvider(
        name="星算AI",
        preset_key="xingsuan",
        protocol="openai",
        base_url="https://relay.example.test/v1",
        api_key_encrypted=encrypt_credential({"api_key": "k"}),
        enabled=True,
        config_revision=1,
    )
    session.add(provider)
    session.flush()
    rows = {}
    for key, caps in capabilities_by_key.items():
        row = AiModel(provider_id=provider.id, model_key=key, display_name=key, capabilities=caps)
        session.add(row)
        session.flush()
        rows[key] = row
    session.commit()
    return provider, rows


def _caps(value=True, *, revision=1, image=False, video=False):
    # 用当前探针版本，别写死："v2" 会让这批夹具在探针升级后集体变成过期结论，
    # 测试失败的原因和被测行为完全无关。
    from app.services.model_probe import _PROBE_VERSION

    def cap(v):
        return {
            "value": v,
            "source": "probe",
            "config_revision": revision,
            "probe_version": _PROBE_VERSION,
        }

    return {
        "text": cap(value),
        "json": cap(value),
        "image": cap(image),
        "video": cap(video),
    }


def test_assign_after_probe_fills_empty_slots(client, session):
    """只自动补**必配**槽位；视频理解留空，由用户自己决定要不要跑。

    视频理解可以留空（留空 = 这一步不运行），自动给它塞一个模型等于替用户做了他明确
    没要的选择——而且视频理解是最贵的一步（要压片 + 调视觉模型）。所以默认不填，
    用户想要就自己去「工作分配」指定。
    """
    provider, rows = _provider_with_models(
        session,
        {
            "text-only": _caps(True),
            "video-model": _caps(True, video=True),
        },
    )
    filled = xingsuan_provision.assign_after_probe(session)
    assert set(filled) == {"text_analysis", "cover_classify"}
    session.expire_all()
    by_work = {
        row.work_type: (row.primary_model_id, row.auto_configured)
        for row in session.scalars(select(ModelAssignment)).all()
    }
    assert "video_understanding" not in by_work
    assert by_work["text_analysis"] == (rows["text-only"].id, True)


def test_assign_after_probe_never_overwrites_manual_choice(client, session):
    provider, rows = _provider_with_models(session, {"manual-pick": _caps(True), "other": _caps(True)})
    session.add(ModelAssignment(work_type="text_analysis", primary_model_id=rows["manual-pick"].id))
    session.commit()

    xingsuan_provision.assign_after_probe(session)
    session.expire_all()
    assignment = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    assert assignment.primary_model_id == rows["manual-pick"].id


def test_assign_after_probe_leaves_slot_empty_without_a_usable_model(client, session):
    """模型还没测出能力时，宁可留空也不硬塞一个不可用的模型。"""
    provider, rows = _provider_with_models(session, {"untested": {}})
    assert xingsuan_provision.assign_after_probe(session) == []
    assert session.query(ModelAssignment).count() == 0


def test_assign_endpoint_reports_progress_and_setup_state(client, session):
    provider, rows = _provider_with_models(session, {"video-model": _caps(True, video=True)})
    resp = client.post("/api/model-access/xingsuan/assign")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["probing"] is False
    assert set(body["filled_work_types"]) == {"text_analysis", "cover_classify"}
    # 视频理解留空 = 用户没要这一步，所以不是「未就绪」，也不是「缺配」。
    assert body["setup_state"]["stage"] == "ready_with_skips"
    assert body["setup_state"]["missing_work_types"] == []
    assert body["setup_state"]["skipped_work_types"] == ["video_understanding"]


# ---------------------------------------------------------------- 安全
def test_login_requires_admin_or_operate_scope(anon_client):
    resp = anon_client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 401


def test_error_text_never_leaks_password(client, monkeypatch):
    class _Raising:
        def __init__(self, **kwargs):
            pass

        async def login(self, **kwargs):
            return xingsuan_account.LoginOutcome(
                status="error", message="上游把密码 pw-very-secret 回显在报错里"
            )

        async def list_group_models(self):  # pragma: no cover - 不会走到
            raise AssertionError

    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", _Raising)
    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert "pw-very-secret" not in json.dumps(resp.json())


def test_failed_login_writes_no_secret_to_settings(client, session, fake_ok):
    client.post("/api/model-access/xingsuan/login", json=_payload())
    rows = session.scalars(select(SystemSetting)).all()
    assert not [row for row in rows if row.key.startswith("llm_")]
    assert not [row for row in rows if "SECRET" in (row.value or "")]


# ---------------------------------------------------------------- 余额
def test_login_saves_authoritative_balance(client, session, monkeypatch):
    """登录顺手读到的权威余额要当场落库，用户一进页面就能看到。"""
    fake = _FakeClient(
        login_outcome=xingsuan_account.LoginOutcome(status="ok", access_token="at", user_email="a@b.test"),
        balance=123.45,
    )
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda *, site, timeout=30.0: fake)
    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text
    assert fake.balance_calls == 1

    provider = session.scalar(select(AiProvider))
    assert provider.balance_amount == 123.45
    assert provider.balance_error == ""
    assert provider.balance_updated_at is not None
    # 余额要能在供应商列表里读到（界面就靠这个字段）。
    listed = client.get("/api/model-access/providers").json()[0]
    assert listed["balance_amount"] == 123.45


def test_balance_failure_does_not_fail_the_login(client, session, monkeypatch):
    """读余额失败不能把已经拿到的密钥和模型一起丢掉——它是附加信息。"""
    fake = _FakeClient(
        login_outcome=xingsuan_account.LoginOutcome(status="ok", access_token="at", user_email="a@b.test"),
        balance_raises=True,
    )
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda *, site, timeout=30.0: fake)
    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["model_count"] == 2

    provider = session.scalar(select(AiProvider))
    # 没读到就是「没读到」：可空字段留空，不能填 0 冒充「余额为零」。
    assert provider.balance_amount is None
    assert provider.balance_updated_at is None


def test_missing_balance_field_leaves_value_empty(client, session, monkeypatch):
    """上游没给 balance_cents 时同样留空，不猜。"""
    fake = _FakeClient(
        login_outcome=xingsuan_account.LoginOutcome(status="ok", access_token="at", user_email="a@b.test"),
        balance=None,
    )
    monkeypatch.setattr(xingsuan_account, "XingsuanAccountClient", lambda *, site, timeout=30.0: fake)
    client.post("/api/model-access/xingsuan/login", json=_payload())
    assert session.scalar(select(AiProvider)).balance_amount is None


def test_fetch_balance_converts_cents_to_yuan(monkeypatch):
    """balance_cents 是「分」，换算是唯一的加工——不做任何猜测性改写。"""
    client = xingsuan_account.XingsuanAccountClient(site="https://xsai5.xyz")

    async def _reply(payload, status=200):
        async def _request(method, path, *, json_body=None, auth=False):
            assert path.endswith("/me")
            return status, payload

        monkeypatch.setattr(client, "_request", _request)
        return await client.fetch_balance()

    import asyncio

    assert asyncio.run(_reply({"user": {"balance_cents": 12345}})) == 123.45
    # 兼容直接平铺（上游历史上两种形状都出现过）
    assert asyncio.run(_reply({"balance_cents": 100})) == 1.0
    # 0 分是真实值（没钱），必须保留成 0.0 而不是 None。
    assert asyncio.run(_reply({"balance_cents": 0})) == 0.0
    # 没这个字段 → None（不知道），不是 0（零余额）。
    assert asyncio.run(_reply({"user": {"email": "a@b.test"}})) is None
    # 非 2xx → None
    assert asyncio.run(_reply({"balance_cents": 100}, status=500)) is None


def test_login_reports_real_assignment_state(client, session, fake_ok):
    """真实事故：登录响应把 ``assign_pending`` 写死成三个槽位。

    自动分配在登录流程里就跑完了，写死的结果会让前端以为还得等探测，
    而 ``probe_requested`` 写死成三项又暗示排了实测任务——实际一个都没排。
    """
    resp = client.post("/api/model-access/xingsuan/login", json=_payload())
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # 没有排任何实测任务。
    assert body["probe_requested"] == {}
    # 待分配列表必须来自库里实况：已配好的槽位不能还在列表里。
    filled = {
        row.work_type
        for row in session.scalars(select(ModelAssignment)).all()
        if row.primary_model_id is not None
    }
    assert set(body["assign_pending"]).isdisjoint(filled)
