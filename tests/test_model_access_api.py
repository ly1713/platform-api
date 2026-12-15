"""模型接入 API：双轨鉴权、脱敏、导入、分配与审计查询。"""

import json

from sqlalchemy import select

from app.core.api_auth import generate_key
from app.core.crypto import encrypt_credential
from app.models import AiModel, AiProvider, ApiKey, ModelAssignment, ModelCallAttempt, SystemSetting


def _key():
    return encrypt_credential({"api_key": "test-key"})


def _api_key(session, scopes=("admin",), *, raw: str | None = None) -> str:
    if raw is None:
        raw, key_hash, prefix = generate_key()
    else:
        import hashlib

        key_hash, prefix = hashlib.sha256(raw.encode()).hexdigest(), raw[:10]
    session.add(
        ApiKey(
            name="test",
            key_hash=key_hash,
            prefix=prefix,
            scopes=list(scopes),
            rate_limit_per_min=1000,
        )
    )
    session.commit()
    return raw


def test_create_provider_encrypts_and_redacts(client, session):
    resp = client.post(
        "/api/model-access/providers",
        json={
            "name": "我的 OpenAI",
            "preset_key": "openai",
            "protocol": "openai",
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-secret-value",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["has_api_key"] is True
    assert "secret" not in json.dumps(body)
    row = session.scalar(select(AiProvider))
    assert row is not None and row.api_key_encrypted and "sk-secret-value" not in row.api_key_encrypted


def test_legacy_status_is_visible_without_secret_values(client, session):
    session.add(SystemSetting(key="llm_base_url", value="https://legacy.example/v1"))
    session.add(SystemSetting(key="llm_model", value="legacy-model"))
    session.commit()

    response = client.get("/api/model-access/legacy")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["detected"] is True
    assert "legacy-model" not in json.dumps(body)
    assert "sk-" not in json.dumps(body)


def test_import_models_and_list_not_expose_ciphertext(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=True,
    )
    session.add(provider)
    session.commit()
    resp = client.post(
        "/api/model-access/models/import",
        json={
            "provider_id": provider.id,
            "models": [{"model_key": "m1", "display_name": "M1"}],
            "probe": {"text": False, "image": False, "video": False},
        },
    )
    assert resp.status_code == 200, resp.text
    listed = client.get("/api/model-access/models")
    assert listed.status_code == 200
    text = json.dumps(listed.json())
    assert "cipher" not in text
    assert listed.json()[0]["model_key"] == "m1"


def test_setup_state_tracks_generic_provider_model_progression(client, session):
    assert client.get("/api/model-access/assignments").json()["setup_state"]["stage"] == "no_provider"

    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=False,
    )
    session.add(provider)
    session.commit()
    assert client.get("/api/model-access/assignments").json()["setup_state"]["stage"] == "provider_disabled"

    provider.enabled = True
    session.commit()
    assert client.get("/api/model-access/assignments").json()["setup_state"]["stage"] == "no_models"

    model = AiModel(
        provider_id=provider.id,
        model_key="m1",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1},
            "json": {"value": True, "source": "probe", "config_revision": 1},
        },
    )
    session.add(model)
    session.commit()
    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "no_assignment"

    client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": model.id, "fallback_model_id": None},
    )
    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["ready"] is False
    assert state["assigned_work_types"] == ["text_analysis"]
    # 四个槽位全部可留空：没配的**都不**算缺配，只算「这一步会跳过」。
    # 把它们画成红色缺失，等于催用户去配他明确没要的模型。
    assert state["missing_work_types"] == []
    assert set(state["leave_empty_work_types"]) == {
        "text_analysis", "cover_classify", "video_understanding", "prefilter",
    }
    # 执行方默认是「平台自己跑」、判类默认开着：这两处留空会让步骤跳过，必须说出来。
    assert "video_understanding" in state["skipped_work_types"]
    assert "cover_classify" in state["skipped_work_types"]
    # 初筛默认关着：留空没有后果，不该被报成会跳过。
    assert "prefilter" not in state["skipped_work_types"]


def test_setup_state_rejects_assignment_with_stale_video_capability(client, session):
    """An assignment is not ready when its model cannot serve that work now."""
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    common = {
        "text": {"value": True, "source": "probe", "config_revision": 1},
        "json": {"value": True, "source": "probe", "config_revision": 1},
    }
    text = AiModel(provider_id=provider.id, model_key="text-only", capabilities=common)
    video = AiModel(
        provider_id=provider.id,
        model_key="vision",
        capabilities={**common, "video": {"value": True, "source": "probe", "config_revision": 1}},
        probe_status="passed",
    )
    session.add_all([text, video])
    session.commit()
    for work_type in ("text_analysis", "cover_classify"):
        assert client.put(
            f"/api/model-access/assignments/{work_type}",
            json={"primary_model_id": text.id, "fallback_model_id": None},
        ).status_code == 200
    assert client.put(
        "/api/model-access/assignments/video_understanding",
        json={"primary_model_id": video.id, "fallback_model_id": None},
    ).status_code == 200

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "ready"
    assert state["ready"] is True

    provider.config_revision = 2
    session.commit()
    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "assignment_invalid"
    assert state["ready"] is False
    assert state["missing_work_types"] == [
        "text_analysis", "cover_classify", "video_understanding"
    ]


def test_cover_classify_requires_image_when_cover_based_classification_is_enabled(client, session):
    """Setup state must follow the same capability requirements as runtime."""
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    text_only = AiModel(
        provider_id=provider.id,
        model_key="text-only",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1},
            "json": {"value": True, "source": "probe", "config_revision": 1},
            "image": {"value": False, "source": "probe", "config_revision": 1},
        },
    )
    video = AiModel(
        provider_id=provider.id,
        model_key="vision",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1},
            "json": {"value": True, "source": "probe", "config_revision": 1},
            "video": {"value": True, "source": "probe", "config_revision": 1},
        },
    )
    session.add_all([text_only, video])
    session.commit()
    for work_type in ("text_analysis", "cover_classify"):
        assert client.put(
            f"/api/model-access/assignments/{work_type}",
            json={"primary_model_id": text_only.id, "fallback_model_id": None},
        ).status_code == 200
    assert client.put(
        "/api/model-access/assignments/video_understanding",
        json={"primary_model_id": video.id, "fallback_model_id": None},
    ).status_code == 200

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert "cover_classify" not in state["missing_work_types"]

    session.add(SystemSetting(key="process_classify_enabled", value="true"))
    session.add(SystemSetting(key="process_use_cover", value="true"))
    session.commit()
    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "assignment_invalid"
    assert "cover_classify" in state["missing_work_types"]


def test_setup_state_requires_decryptable_provider_credential(client, session):
    """Legacy capabilities alone must not make a credential-less provider ready."""
    from app.core.crypto import encrypt_credential

    no_key = AiProvider(
        name="no-key",
        preset_key="custom",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_encrypted=encrypt_credential({}),
        enabled=True,
        config_revision=1,
    )
    session.add(no_key)
    session.flush()
    model = AiModel(
        provider_id=no_key.id,
        model_key="legacy-model",
        probe_status="untested",
        capabilities={
            "text": {"value": True, "source": "legacy", "config_revision": 1},
            "json": {"value": True, "source": "legacy", "config_revision": 1},
            "video": {"value": True, "source": "legacy", "config_revision": 1},
        },
    )
    session.add(model)
    session.commit()
    for work_type in ("text_analysis", "cover_classify", "video_understanding"):
        assert client.put(
            f"/api/model-access/assignments/{work_type}",
            json={"primary_model_id": model.id, "fallback_model_id": None},
        ).status_code == 200

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["ready"] is False
    assert state["stage"] == "no_models"


def test_setup_state_surfaces_legacy_capabilities_as_unverified_not_green(client, session):
    """Legacy continuity is allowed, but the UI must say the capability is unproven."""
    provider = AiProvider(
        name="legacy-provider", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted=_key(), enabled=True,
        config_revision=1,
    )
    session.add(provider)
    session.flush()
    caps = {
        "text": {"value": True, "source": "legacy", "config_revision": 1},
        "json": {"value": True, "source": "legacy", "config_revision": 1},
        "video": {"value": True, "source": "legacy", "config_revision": 1},
    }
    model = AiModel(provider_id=provider.id, model_key="legacy", capabilities=caps)
    session.add(model)
    session.flush()
    for work_type in ("text_analysis", "cover_classify", "video_understanding"):
        session.add(ModelAssignment(
            work_type=work_type, primary_model_id=model.id, legacy_pending_validation=True,
        ))
    session.commit()

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "verify_recommended"
    assert state["ready"] is False
    assert state["unverified_work_types"] == [
        "text_analysis", "cover_classify", "video_understanding"
    ]


def test_assignment_configured_matches_fallback_only_semantics(client, session):
    from app.core.crypto import encrypt_credential

    provider = AiProvider(
        name="p",
        preset_key="custom",
        protocol="openai",
        base_url="https://api.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "key"}),
        enabled=True,
        config_revision=1,
    )
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id,
        model_key="m1",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1},
            "json": {"value": True, "source": "probe", "config_revision": 1},
        },
    )
    session.add(model)
    session.commit()
    assert client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": None, "fallback_model_id": model.id},
    ).status_code == 200

    body = client.get("/api/model-access/assignments").json()
    item = next(row for row in body["assignments"] if row["work_type"] == "text_analysis")
    assert item["configured"] is True
    assert item["primary_configured"] is False


def test_assignment_validation_and_update(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted="cipher", enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    caps = {
        "text": {"value": True, "source": "probe", "config_revision": 1},
        "json": {"value": True, "source": "probe", "config_revision": 1},
    }
    model = AiModel(provider_id=provider.id, model_key="m1", capabilities=caps)
    session.add(model)
    session.commit()
    resp = client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": model.id, "fallback_model_id": None},
    )
    assert resp.status_code == 200, resp.text
    assignment = session.scalar(
        select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis")
    )
    assert assignment.primary_model_id == model.id
    assert assignment.auto_configured is False

    bad = client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": model.id, "fallback_model_id": model.id},
    )
    assert bad.status_code == 422


def test_read_scope_can_read_but_not_create(anon_client, session):
    raw = _api_key(session, scopes=("read",))
    headers = {"Authorization": f"Bearer {raw}"}
    assert anon_client.get("/api/model-access/models", headers=headers).status_code == 200
    denied = anon_client.post(
        "/api/model-access/providers",
        headers=headers,
        json={"name": "x", "protocol": "openai", "base_url": "https://x/v1", "api_key": "k"},
    )
    assert denied.status_code == 403


def test_operate_cannot_change_provider_connection(anon_client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://old.example.com/v1",
        api_key_encrypted="cipher",
    )
    session.add(provider)
    session.commit()
    raw = _api_key(session, scopes=("operate",))
    headers = {"Authorization": f"Bearer {raw}"}
    resp = anon_client.patch(
        f"/api/model-access/providers/{provider.id}",
        headers=headers,
        json={"base_url": "https://evil.example.com/v1"},
    )
    assert resp.status_code == 403


def test_provider_test_and_discovery_handle_undecryptable_key(client, session):
    provider = AiProvider(
        name="broken", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted="not-a-valid-ciphertext",
    )
    session.add(provider)
    session.commit()

    tested = client.post(f"/api/model-access/providers/{provider.id}/test")
    assert tested.status_code == 200
    assert tested.json()["ok"] is False
    assert "not-a-valid" not in json.dumps(tested.json())

    discovered = client.post(f"/api/model-access/providers/{provider.id}/discover-models")
    assert discovered.status_code == 502
    assert "无法读取模型清单" in discovered.json()["detail"]


def test_provider_connection_change_keeps_capabilities_visible_as_stale(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://old.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "old-key"}), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    session.add(
        AiModel(
            provider_id=provider.id,
            model_key="m1",
            capabilities={
                "text": {"value": True, "source": "probe", "config_revision": 1},
                "json": {"value": True, "source": "probe", "config_revision": 1},
            },
            probe_status="passed",
        )
    )
    session.commit()

    resp = client.patch(
        f"/api/model-access/providers/{provider.id}",
        json={"base_url": "https://new.example.com/v1", "api_key": "new-key"},
    )
    assert resp.status_code == 200, resp.text

    models = client.get("/api/model-access/models").json()
    assert models[0]["probe_status"] == "untested"
    assert models[0]["capabilities"]["text"]["source"] == "stale"
    assert models[0]["capabilities"]["text"]["value"] is False
    assert models[0]["capabilities"]["text"]["detail"] == "供应商连接配置已变更，需重新检测"


def test_api_key_change_marks_capabilities_stale(client, session):
    from app.core.crypto import encrypt_credential

    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "old-key"}),
        enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    session.add(AiModel(
        provider_id=provider.id,
        model_key="m1",
        capabilities={"text": {"value": True, "source": "probe", "config_revision": 1}},
        probe_status="passed",
    ))
    session.commit()

    response = client.patch(
        f"/api/model-access/providers/{provider.id}", json={"api_key": "new-key"}
    )
    assert response.status_code == 200, response.text
    session.refresh(provider)
    assert provider.config_revision == 2
    models = client.get("/api/model-access/models").json()
    assert models[0]["capabilities"]["text"]["source"] == "stale"


def test_provider_connection_change_only_clears_its_own_pending_flag(client, session):
    changed = AiProvider(
        name="changed", preset_key="custom", protocol="openai",
        base_url="https://changed.example/v1",
        api_key_encrypted=encrypt_credential({"api_key": "old-key"}), config_revision=1,
    )
    other = AiProvider(
        name="other", preset_key="custom", protocol="openai",
        base_url="https://other.example/v1", api_key_encrypted="cipher", config_revision=1,
    )
    session.add_all([changed, other])
    session.flush()
    changed_model = AiModel(provider_id=changed.id, model_key="changed-model", capabilities={})
    other_model = AiModel(provider_id=other.id, model_key="other-model", capabilities={})
    session.add_all([changed_model, other_model])
    session.flush()
    session.add_all([
        ModelAssignment(work_type="text_analysis", primary_model_id=changed_model.id, legacy_pending_validation=True),
        ModelAssignment(work_type="cover_classify", primary_model_id=other_model.id, legacy_pending_validation=True),
    ])
    session.commit()

    response = client.patch(
        f"/api/model-access/providers/{changed.id}",
        json={"base_url": "https://changed2.example/v1", "api_key": "new-key"},
    )
    assert response.status_code == 200, response.text
    session.expire_all()
    changed_flag = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis"))
    other_flag = session.scalar(select(ModelAssignment).where(ModelAssignment.work_type == "cover_classify"))
    # Connection changes never assert "validated": the pending warning must stay
    # until a real probe succeeds or the user manually marks the capability.
    assert changed_flag.legacy_pending_validation is True
    assert other_flag.legacy_pending_validation is True


def test_api_key_channel_ignores_admin_cookie(anon_client, session):
    raw = _api_key(session, scopes=("read",))
    anon_client.cookies.set("xsai_session", "garbage")
    resp = anon_client.get(
        "/api/model-access/models", headers={"Authorization": f"Bearer {raw}"}
    )
    assert resp.status_code == 200


def test_calls_query_returns_full_error(client, session):
    session.add(
        ModelCallAttempt(
            attempt_group_id="g1", work_type="text_analysis", operation="analyze", role="primary",
            provider_name="p", model_key="m", status="error", error_class="server",
            error_message="HTTP 500: boom",
        )
    )
    session.commit()
    resp = client.get("/api/model-access/calls/g1")
    assert resp.status_code == 200
    assert resp.json()[0]["error_message"] == "HTTP 500: boom"


def test_calls_list_returns_total_header_filters_and_asset_title(client, session):
    from app.models import ContentItem, MediaAsset

    content = ContentItem(account_id=1, platform="bilibili", external_id="x", title="测试素材")
    session.add(content)
    session.flush()
    asset = MediaAsset(content_id=content.id)
    session.add(asset)
    session.flush()
    session.add_all(
        [
            ModelCallAttempt(
                attempt_group_id="g1", work_type="text_analysis", operation="analyze", role="primary",
                provider_name="p", model_key="m", status="ok", asset_id=asset.id, duration_ms=12,
            ),
            ModelCallAttempt(
                attempt_group_id="g2", work_type="video_understanding", operation="understand_video",
                role="primary", provider_name="p", model_key="m", status="error", error_class="timeout",
                error_message="读取超过 90 秒",
            ),
        ]
    )
    session.commit()

    resp = client.get("/api/model-access/calls?work_type=text_analysis&limit=10")
    assert resp.status_code == 200
    assert resp.headers["X-Total-Count"] == "1"
    body = resp.json()
    assert len(body) == 1
    assert body[0]["asset_title"] == "测试素材"
    assert body[0]["duration_ms"] == 12


def test_calls_list_redacts_legacy_error_and_request_meta_on_read(client, session):
    session.add(
        ModelCallAttempt(
            attempt_group_id="g1", work_type="text_analysis", operation="analyze", role="primary",
            provider_name="p", model_key="m", status="error",
            error_message="upstream echoed api_key=legacy-secret-123",
            request_meta={"authorization": "Bearer legacy-secret-123", "protocol": "openai"},
        )
    )
    session.commit()

    row = client.get("/api/model-access/calls").json()[0]
    assert "legacy-secret-123" not in row["error_message"]
    assert "legacy-secret-123" not in json.dumps(row["request_meta"])


def test_model_payload_exposes_effective_protocol(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted="cipher",
    )
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="m", capabilities={})
    session.add(model)
    session.commit()

    row = client.get("/api/model-access/models").json()[0]
    assert row["protocol"] == "openai"          # 继承供应商
    assert row["protocol_source"] == "inherit"
    assert row["protocol_override"] is None
    assert row["provider_protocol"] == "openai"


def test_patch_model_protocol_sets_manual_and_frees_inherit(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted="cipher",
    )
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="m", capabilities={})
    session.add(model)
    session.commit()

    patched = client.patch(f"/api/model-access/models/{model.id}", json={"protocol": "gemini"})
    assert patched.status_code == 200
    assert patched.json()["protocol"] == "gemini"
    assert patched.json()["protocol_source"] == "manual"

    restored = client.patch(f"/api/model-access/models/{model.id}", json={"protocol_source": "inherit"})
    assert restored.status_code == 200
    assert restored.json()["protocol"] == "openai"       # 回到继承
    assert restored.json()["protocol_override"] is None


def test_patch_model_protocol_rejects_unknown(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted="cipher",
    )
    session.add(provider)
    session.flush()
    model = AiModel(provider_id=provider.id, model_key="m", capabilities={})
    session.add(model)
    session.commit()

    bad = client.patch(f"/api/model-access/models/{model.id}", json={"protocol": "bogus"})
    assert bad.status_code == 422


def test_changing_model_protocol_marks_capabilities_stale(client, session):
    from app.services.model_access_service import capabilities_of

    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai",
        base_url="https://api.example.com/v1", api_key_encrypted="cipher",
        enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id, model_key="m",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1, "protocol": "openai"},
        },
    )
    session.add(model)
    session.commit()

    # 同一协议下能力有效
    assert capabilities_of(model, provider)["text"]["value"] is True

    resp = client.patch(f"/api/model-access/models/{model.id}", json={"protocol": "gemini"})
    assert resp.status_code == 200
    session.refresh(model)
    caps = capabilities_of(model, provider)
    assert caps["text"]["value"] is False
    assert caps["text"]["source"] == "stale"
    assert "协议" in caps["text"]["detail"]


def test_every_slot_can_be_left_empty(client, session):
    """**加工槽位全部**允许留空：留空即那一步不运行，不算「配置未完成」。

    曾经只有初筛和视频理解可留空，文字分析与封面判类被强制必配。那意味着
    「所有模型都能留空」这句话是不成立的——用户配到一半停下，看到的是红色的
    「分配不完整」。现在留空是每个槽位都有的合法选择。

    注意 ``leave_empty_work_types`` 只列**加工槽位**：语义检索那两个槽位虽然
    同样可以不配，但「留空」对它们讲不通（它们不在加工链路上，不配不会跳过任何
    步骤），所以不出现在这份「哪些步骤会跳过」的清单里。
    """
    from app.services.model_access_service import (
        OPTIONAL_WORK_TYPES,
        RETRIEVAL_WORK_TYPES,
        WORK_TYPES,
    )

    assert OPTIONAL_WORK_TYPES == frozenset(WORK_TYPES)
    assert set(WORK_TYPES) == {
        "text_analysis",
        "cover_classify",
        "video_understanding",
        "prefilter",
        "embedding",
        "reranking",
    }
    assert set(RETRIEVAL_WORK_TYPES) == {"embedding", "reranking"}

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    # 一个都没配，但它们是「可留空」，不该出现在「必配但缺失」列表里。
    assert state["missing_work_types"] == []
    assert set(state["leave_empty_work_types"]) == set(WORK_TYPES) - set(RETRIEVAL_WORK_TYPES)
    # 检索槽位没配 = 素材库少一个搜索入口，不是「有步骤会跳过」。
    assert "embedding" not in state["skipped_work_types"]
    assert "reranking" not in state["skipped_work_types"]


def test_left_empty_video_slot_is_a_choice_not_a_defect(client, session):
    """留空视频理解 = 用户选择不做，不是「配置坏了」。

    执行方是「平台自己跑」时留空依然合法：理解步骤会被标成 skipped，不会炸成失败。
    但状态不能报「全部就绪」——用户得知道那些步骤不会跑。
    """
    from app.core.understand_settings import get_understand_settings
    from app.models import SystemSetting

    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    text = AiModel(
        provider_id=provider.id,
        model_key="text-only",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1},
            "json": {"value": True, "source": "probe", "config_revision": 1},
        },
    )
    session.add(text)
    session.commit()
    for work_type in ("text_analysis", "cover_classify"):
        assert client.put(
            f"/api/model-access/assignments/{work_type}",
            json={"primary_model_id": text.id, "fallback_model_id": None},
        ).status_code == 200
    # 视频理解刻意留空（显式写入空分配，等价于用户在界面上点「留空」）
    assert client.put(
        "/api/model-access/assignments/video_understanding",
        json={"primary_model_id": None, "fallback_model_id": None},
    ).status_code == 200

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert get_understand_settings(session)["executor"] == "internal"
    # 不是错误、不是缺配，但也不说「全部就绪」
    assert state["stage"] == "ready_with_skips"
    assert state["missing_work_types"] == []
    assert state["skipped_work_types"] == ["video_understanding"]
    assert "video_understanding" in state["leave_empty_work_types"]

    # 执行方切成「关闭」后，留空连后果都没有了，状态回到干净的 ready。
    session.add(SystemSetting(key="understand_executor", value="off"))
    session.commit()
    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "ready"
    assert state["skipped_work_types"] == []


# ---------------------------------------------------------------- 四个槽位全部可留空
def test_leaving_every_slot_empty_is_a_complete_choice(client, session):
    """四个槽位全部留空，是一份**完整**的配置，不是「什么都没配」。

    曾经只有初筛与视频理解可留空。现在文字分析与封面判类也能留空，于是出现了
    一种以前不存在的新状态：用户一个模型都不要。它必须报 ``ready_with_skips``
    而不是红色的「导入并检测模型」——后者会催他配一堆他明确不要的东西。
    """
    for work_type in ("text_analysis", "cover_classify", "video_understanding", "prefilter"):
        assert client.put(
            f"/api/model-access/assignments/{work_type}",
            json={"primary_model_id": None, "fallback_model_id": None},
        ).status_code == 200

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "ready_with_skips"
    assert state["title"] == "已配置，所有加工步骤都留空"
    assert state["ready"] is False  # 不谎报「全部就绪」：步骤确实会跳过
    assert state["missing_work_types"] == []
    assert set(state["left_empty_work_types"]) == {
        "text_analysis", "cover_classify", "video_understanding", "prefilter",
    }


def test_all_left_empty_works_when_some_slots_have_no_row_at_all(client, session):
    """只点过三个槽位留空（第四个在库里根本没行）也必须算「全留空」。

    真实库就是这样：界面上用户只对「文字分析 / 封面判类 / 视频理解」点过留空，
    ``prefilter`` 从来没碰过，于是 ``model_assignment`` 里压根没有那一行。
    按「四个槽位都要有留空记录」判定的话，这个最常见的真实情况永远判不成立，
    页面继续催他「分配工作模型」——正是他明确拒绝的事。2026-12-06 NAS 实测踩到。
    """
    for work_type in ("text_analysis", "cover_classify", "video_understanding"):
        assert client.put(
            f"/api/model-access/assignments/{work_type}",
            json={"primary_model_id": None, "fallback_model_id": None},
        ).status_code == 200
    # prefilter 一次都没碰过，库里没有它的 model_assignment 行。
    assert session.scalar(
        select(ModelAssignment).where(ModelAssignment.work_type == "prefilter")
    ) is None

    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "ready_with_skips", state
    assert state["title"] == "已配置，所有加工步骤都留空"


def test_fresh_install_with_no_rows_is_not_mistaken_for_all_left_empty(client, session):
    """反向守卫：刚装好、一行都没有，不能被当成「全留空」而跳过引导。"""
    assert session.query(ModelAssignment).count() == 0
    state = client.get("/api/model-access/assignments").json()["setup_state"]
    assert state["stage"] == "no_provider"
    assert state["title"] != "已配置，所有加工步骤都留空"


def test_left_empty_choice_survives_reload_and_auto_assign(client, session):
    """「留空」要被记住，且自动配置不许把它填回去。

    没有 ``left_empty`` 这一位时，留空与「还没配」在库里长得一样，于是星算登录后的
    自动配置会把用户刚清掉的槽位重新填上——他的选择被后台任务悄悄推翻了。
    """
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    caps = {
        "text": {"value": True, "source": "probe", "config_revision": 1},
        "json": {"value": True, "source": "probe", "config_revision": 1},
    }
    session.add(AiModel(provider_id=provider.id, model_key="m", capabilities=caps))
    session.commit()

    assert client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": None, "fallback_model_id": None},
    ).status_code == 200

    listed = {
        row["work_type"]: row
        for row in client.get("/api/model-access/assignments").json()["assignments"]
    }
    assert listed["text_analysis"]["left_empty"] is True
    # 指定了模型的槽位不是「留空」。
    assert listed["video_understanding"]["left_empty"] is False

    from app.services.xingsuan_provision import assign_after_probe

    assign_after_probe(session)
    session.expire_all()
    row = session.scalar(
        select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis")
    )
    assert row.primary_model_id is None, "自动配置把用户明确留空的槽位填回去了"
    assert row.left_empty is True


def test_assigning_a_model_clears_the_left_empty_choice(client, session):
    """从「留空」切回「指定模型」后，不能再被当成留空。"""
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://api.example.com/v1",
        api_key_encrypted=_key(), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.flush()
    model = AiModel(
        provider_id=provider.id,
        model_key="m",
        capabilities={
            "text": {"value": True, "source": "probe", "config_revision": 1},
            "json": {"value": True, "source": "probe", "config_revision": 1},
        },
    )
    session.add(model)
    session.commit()

    client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": None, "fallback_model_id": None},
    )
    assert client.put(
        "/api/model-access/assignments/text_analysis",
        json={"primary_model_id": model.id, "fallback_model_id": None},
    ).status_code == 200
    session.expire_all()
    row = session.scalar(
        select(ModelAssignment).where(ModelAssignment.work_type == "text_analysis")
    )
    assert row.primary_model_id == model.id
    assert row.left_empty is False


def test_patch_provider_address_change_requires_a_new_key(client, session):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://old.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "old-key"}), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.commit()

    # 只换地址不带新密钥：拒绝（否则旧密钥会被发往新地址）。
    resp = client.patch(
        f"/api/model-access/providers/{provider.id}",
        json={"base_url": "https://new.example.com/v1"},
    )
    assert resp.status_code == 422
    session.refresh(provider)
    assert provider.base_url == "https://old.example.com/v1"

    # 换地址但复用旧密钥：拒绝。
    resp = client.patch(
        f"/api/model-access/providers/{provider.id}",
        json={"base_url": "https://new.example.com/v1", "api_key": "old-key"},
    )
    assert resp.status_code == 422

    # 换地址 + 新密钥：允许并落库。
    resp = client.patch(
        f"/api/model-access/providers/{provider.id}",
        json={"base_url": "https://new.example.com/v1", "api_key": "new-key"},
    )
    assert resp.status_code == 200, resp.text
    session.refresh(provider)
    assert provider.base_url == "https://new.example.com/v1"
    assert crypto_decrypt(provider.api_key_encrypted)["api_key"] == "new-key"


def crypto_decrypt(value):
    from app.core.crypto import decrypt_credential

    return decrypt_credential(value)


def test_preview_models_stored_key_cannot_be_sent_to_another_base_url(client, session, monkeypatch):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://old.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "stored-key"}), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.commit()

    called = {}

    async def fake_fetch(row, api_key, **kwargs):
        called["base_url"] = row.base_url
        called["api_key"] = api_key
        return ["m1"]

    monkeypatch.setattr("app.api.model_access._fetch_model_names", fake_fetch)

    resp = client.post(
        "/api/model-access/providers/preview-models",
        json={"protocol": "openai", "base_url": "https://attacker.example/v1", "provider_id": provider.id},
    )
    assert resp.status_code == 422
    assert "base_url" not in called

    resp = client.post(
        "/api/model-access/providers/preview-models",
        json={"protocol": "openai", "base_url": "https://old.example.com/v1", "provider_id": provider.id},
    )
    assert resp.status_code == 200, resp.text
    assert called == {"base_url": "https://old.example.com/v1", "api_key": "stored-key"}


def test_provider_import_address_change_needs_new_key_and_verification(client, session, monkeypatch):
    provider = AiProvider(
        name="p", preset_key="custom", protocol="openai", base_url="https://old.example.com/v1",
        api_key_encrypted=encrypt_credential({"api_key": "old-key"}), enabled=True, config_revision=1,
    )
    session.add(provider)
    session.commit()

    base_body = {
        "provider_id": provider.id,
        "protocol": "openai",
        "base_url": "https://new.example.com/v1",
        "models": [{"model_key": "m1"}],
        "probe": {"text": False, "image": False, "video": False},
    }

    resp = client.post("/api/model-access/providers/import-models", json=base_body)
    assert resp.status_code == 422

    resp = client.post(
        "/api/model-access/providers/import-models", json={**base_body, "api_key": "old-key"}
    )
    assert resp.status_code == 422

    calls = {"n": 0}

    async def failing_fetch(row, api_key, **kwargs):
        calls["n"] += 1
        raise RuntimeError("上游 401")

    monkeypatch.setattr("app.api.model_access._fetch_model_names", failing_fetch)
    resp = client.post(
        "/api/model-access/providers/import-models", json={**base_body, "api_key": "new-key"}
    )
    assert resp.status_code == 502
    assert "new-key" not in resp.text
    session.expire_all()
    row = session.get(AiProvider, provider.id)
    assert row.base_url == "https://old.example.com/v1"

    async def good_fetch(row, api_key, **kwargs):
        calls["n"] += 1
        return ["m1"]

    monkeypatch.setattr("app.api.model_access._fetch_model_names", good_fetch)
    resp = client.post(
        "/api/model-access/providers/import-models", json={**base_body, "api_key": "new-key"}
    )
    assert resp.status_code == 200, resp.text
    session.expire_all()
    row = session.get(AiProvider, provider.id)
    assert row.base_url == "https://new.example.com/v1"
