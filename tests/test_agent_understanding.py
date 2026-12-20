"""视频理解外移通道：取料 / 认领 / 回传 / 签名下载的端到端验收。

这些测试的作用是钉住**外部 agent 真正会走的那条路**：带 Key 调 HTTP、按签名下载、
回传结果。契约层与租约层的单测在别的文件，这里只验证「拼起来能通」以及三条红线：

- 越权 Key 403（只读 Key 不能交作业）；
- 坏契约 422 **并逐条给原因**（外部只能靠这个自纠）；
- 签名过期 / 被篡改 403（否则知道 asset_id 就能下载整库素材）。
"""

import time

import pytest
from sqlalchemy import select


def _api_key(db, scopes):
    """造一把真实可用的 Key（走 api_auth 的哈希，不是假对象）。"""
    from app.core import api_auth
    from app.models import ApiKey

    raw, key_hash, prefix = api_auth.generate_key()
    row = ApiKey(name="tester", key_hash=key_hash, prefix=prefix, scopes=list(scopes), enabled=True)
    db.add(row)
    db.commit()
    return raw


def _external_asset(
    db,
    root_path,
    *,
    with_video=True,
    category="knowledge",
    transcribe_status="done",
    transcript_text="这是一段测试转录，用于验证外部理解链路是否走得通。",
):
    """一条已判定外派的素材：external 模式 + 视频文件 + 转录。"""
    import os

    from app.models import (
        ContentItem,
        MediaAsset,
        PipelineRun,
        PipelineStep,
        StorageRoot,
        SystemSetting,
        Transcript,
    )
    from app.services.workflow_engine import register_workflow

    def _set(key, value):
        row = db.scalar(select(SystemSetting).where(SystemSetting.key == key))
        if row is None:
            db.add(SystemSetting(key=key, value=str(value)))
        else:
            row.value = str(value)

    _set("understand_executor", "external")
    # 签名下载与料包都要读物理文件，没有存储根就定位不到素材（resolve_asset_root 会抛）。
    db.add(StorageRoot(name="ua-root", path=str(root_path), is_default=True))
    db.commit()

    content = ContentItem(
        account_id=1,
        platform="douyin",
        external_id="ua1",
        content_type="video",
        title="外派素材",
        url="https://example.test/v",
        duration_sec=90,
        auto_category=category,
    )
    db.add(content)
    db.flush()
    asset = MediaAsset(
        content_id=content.id,
        relative_path="douyin/ua/1",
        video_file="v.mp4" if with_video else "",
        download_status="done",
        transcribe_status=transcribe_status,
    )
    db.add(asset)
    db.flush()
    db.add(
        Transcript(
            asset_id=asset.id,
            full_text=transcript_text,
            language="zh" if transcript_text else "",
            model="base" if transcript_text else "",
            segments=[{"start": 0, "end": 3, "text": "这是一段测试转录"}] if transcript_text else [],
        )
    )
    db.commit()

    if with_video:
        from app.core import storage

        directory = storage.resolve_asset_dir(db, asset)
        if directory:
            os.makedirs(directory, exist_ok=True)
            with open(os.path.join(directory, "v.mp4"), "wb") as fh:
                fh.write(b"\x00" * 32)

    register_workflow(db, asset.id, ["breakdown"], commit=True)
    run = db.scalar(select(PipelineRun).where(PipelineRun.asset_id == asset.id).order_by(PipelineRun.id.desc()))
    step = db.scalar(
        select(PipelineStep).where(PipelineStep.run_id == run.id, PipelineStep.step == "understand_video")
    )
    assert step.status == "external", f"应当外派，实际 {step.status}"
    return asset.id


@pytest.fixture()
def external_asset(_engine, tmp_path):
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=_engine)
    db = Session()
    asset_id = _external_asset(db, tmp_path)
    db.close()
    return asset_id


@pytest.fixture()
def readonly_headers(_engine):
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=_engine)
    db = Session()
    raw = _api_key(db, ["read"])
    db.close()
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture()
def write_headers(_engine):
    from sqlalchemy.orm import sessionmaker

    Session = sessionmaker(bind=_engine)
    db = Session()
    raw = _api_key(db, ["read", "understand"])
    db.close()
    return {"Authorization": f"Bearer {raw}"}


# --------------------------------------------------------------------------- 队列


def test_pending_lists_only_external_steps(client, external_asset):
    body = client.get("/api/agent/understanding/pending").json()
    assert external_asset in [item["asset_id"] for item in body["items"]]
    assert body["max_attempts"] >= 1


def test_pending_hides_live_leases(client, external_asset, write_headers):
    """被别人认领中的素材不该出现在队列里：外放只会让第二个 agent 白跑一趟。"""
    claimed = client.post(
        f"/api/agent/understanding/{external_asset}/claim", headers=write_headers
    )
    assert claimed.status_code == 200, claimed.text
    body = client.get("/api/agent/understanding/pending").json()
    assert external_asset not in [item["asset_id"] for item in body["items"]]


# --------------------------------------------------------------------------- 料包


def test_packet_carries_media_prompt_and_dimensions(client, external_asset):
    body = client.get(f"/api/agent/understanding/{external_asset}/packet").json()
    assert body["contract_version"] == "ext-v1"
    # 视频地址必须是签名路径，且带三个参数：改了任何一个都该 403。
    path = body["media"]["download_path"]
    assert path.startswith(f"/api/agent/media/{external_asset}?")
    assert "sig=" in path and "exp=" in path
    assert body["media"]["size_bytes"] > 0
    # 提示词必须点名本节类型的维度键，否则外部不知道该答哪些字段。
    keys = [d["key"] for d in body["dimensions"]]
    assert keys and all(key in body["prompt"] for key in keys)
    assert body["category_spec"]["category"] == "knowledge"
    # 外部要看到字段表，不能只给一句「按契约来」。
    assert {f["key"] for f in body["output_schema"]["fields"]} == {"summary", "dimensions", "timeline"}


def test_packet_refuses_untranscribed_asset(client, _engine):
    """缺转录是 409 而不是空串：空串会被外部当成「这条视频没语音」而跳过判断。"""
    from sqlalchemy.orm import sessionmaker

    from app.models import ContentItem, MediaAsset, Transcript
    from app.services.workflow_engine import register_workflow

    Session = sessionmaker(bind=_engine)
    db = Session()
    content = ContentItem(account_id=1, platform="douyin", external_id="no-tr", content_type="video", title="无转录")
    db.add(content)
    db.flush()
    asset = MediaAsset(content_id=content.id, relative_path="douyin/nt/1", video_file="v.mp4", download_status="done")
    db.add(asset)
    db.commit()
    asset_id = asset.id
    register_workflow(db, asset_id, ["understand_video"], commit=True)
    db.close()

    r = client.get(f"/api/agent/understanding/{asset_id}/packet")
    assert r.status_code == 409
    assert "转录" in r.json()["detail"]


def test_packet_and_claim_allow_no_speech_asset_with_empty_transcript(
    client, _engine, tmp_path, write_headers
):
    """无人声导致空转录是内容事实：外部料包/认领/回传全链路照常可用并明确告知模型。"""
    from sqlalchemy.orm import sessionmaker

    from app.core.evidence_class import NO_TRANSCRIPT_GUIDANCE

    Session = sessionmaker(bind=_engine)
    db = Session()
    asset_id = _external_asset(
        db, tmp_path, transcribe_status="no_speech", transcript_text=""
    )
    db.close()

    r = client.get(f"/api/agent/understanding/{asset_id}/packet")
    assert r.status_code == 200, r.text
    packet = r.json()
    assert packet["transcript"]["text"] == ""
    assert "没有语音转录" in packet["prompt"]
    assert NO_TRANSCRIPT_GUIDANCE in packet["prompt"]

    claimed = client.post(
        f"/api/agent/understanding/{asset_id}/claim?agent_name=ext-no-speech",
        headers=write_headers,
    )
    assert claimed.status_code == 200, claimed.text
    claim = claimed.json()
    assert claim["packet"]["transcript"]["text"] == ""
    reported = client.post(
        f"/api/agent/understanding/{asset_id}/report",
        headers=write_headers,
        json={
            "lease_token": claim["lease_token"],
            "result": {
                "summary": "无台词但画面完整",
                "dimensions": {"论点": "先展示结果"},
                "timeline": [{"t": 1.0, "event": "开场展示"}],
            },
        },
    )
    assert reported.status_code == 200, reported.text
    assert reported.json()["status"] == "done"


# --------------------------------------------------------------------------- 认领


def test_claim_returns_lease_and_packet(client, external_asset, write_headers):
    body = client.post(
        f"/api/agent/understanding/{external_asset}/claim?agent_name=ext-1", headers=write_headers
    ).json()
    assert body["lease_token"]
    assert body["agent_name"] == "ext-1"
    assert body["packet"]["asset_id"] == external_asset


def test_readonly_key_cannot_claim(client, external_asset, readonly_headers):
    """只读 Key 能看料（GET packet），但不能交作业。这条边界是 scope 设计的全部意义。"""
    assert client.get(
        f"/api/agent/understanding/{external_asset}/packet", headers=readonly_headers
    ).status_code == 200
    r = client.post(f"/api/agent/understanding/{external_asset}/claim", headers=readonly_headers)
    assert r.status_code == 403
    assert "understand" in r.json()["detail"]


# --------------------------------------------------------------------------- 回传


def test_report_happy_path_releases_downstream(client, _engine, external_asset, write_headers):
    claim = client.post(
        f"/api/agent/understanding/{external_asset}/claim", headers=write_headers
    ).json()
    body = client.post(
        f"/api/agent/understanding/{external_asset}/report",
        headers=write_headers,
        json={
            "lease_token": claim["lease_token"],
            "result": {
                "summary": "外部看完了",
                "dimensions": {"论点": "先抛结论"},
                "timeline": [{"t": 1.5, "event": "开场"}],
            },
            "reported_category": "commerce",
        },
    ).json()
    assert body["status"] == "done"
    assert body["timeline"] == 1
    assert body["category"] == "commerce"

    from sqlalchemy.orm import sessionmaker

    from app.models import PipelineRun, PipelineStep, VideoUnderstanding

    Session = sessionmaker(bind=_engine)
    db = Session()
    row = db.scalar(select(VideoUnderstanding).where(VideoUnderstanding.asset_id == external_asset))
    assert row.produced_by and row.contract_version == "ext-v1"
    step = db.scalar(
        select(PipelineStep)
        .join(PipelineRun, PipelineRun.id == PipelineStep.run_id)
        .where(PipelineRun.asset_id == external_asset, PipelineStep.step == "understand_video")
    )
    assert step.status == "done"
    db.close()


def test_report_bad_shape_returns_422_with_reasons(client, external_asset, write_headers):
    """坏契约要 422 且逐条给原因：外部只有这一份反馈能自纠。"""
    claim = client.post(
        f"/api/agent/understanding/{external_asset}/claim", headers=write_headers
    ).json()
    r = client.post(
        f"/api/agent/understanding/{external_asset}/report",
        headers=write_headers,
        json={"lease_token": claim["lease_token"], "result": ["不是对象"]},
    )
    assert r.status_code == 422
    errors = r.json()["detail"]["errors"]
    assert errors and "JSON 对象" in errors[0]


def test_report_partial_noise_is_dropped_not_rejected(client, external_asset, write_headers):
    """个别非法条目丢弃即可：整份退回会让外部在「大体对了」的情况下无限重试。"""
    claim = client.post(
        f"/api/agent/understanding/{external_asset}/claim", headers=write_headers
    ).json()
    body = client.post(
        f"/api/agent/understanding/{external_asset}/report",
        headers=write_headers,
        json={
            "lease_token": claim["lease_token"],
            "result": {
                "summary": "ok",
                "timeline": [{"t": 0, "event": "好"}, {"t": -3, "event": "坏"}],
            },
        },
    ).json()
    assert body["status"] == "done"
    assert body["timeline"] == 1
    assert any("t 非法" in msg for msg in body["dropped_entries"])


def test_stale_token_after_release_is_rejected(client, external_asset, write_headers):
    claim = client.post(
        f"/api/agent/understanding/{external_asset}/claim", headers=write_headers
    ).json()
    assert client.post(
        f"/api/agent/understanding/{external_asset}/release",
        headers=write_headers,
        json={"lease_token": claim["lease_token"], "reason": "放弃"},
    ).status_code == 200
    r = client.post(
        f"/api/agent/understanding/{external_asset}/report",
        headers=write_headers,
        json={"lease_token": claim["lease_token"], "result": {"summary": "迟到"}},
    )
    assert r.status_code == 409


# --------------------------------------------------------------------------- 签名下载


def test_media_download_works_without_auth_header(anon_client, external_asset):
    """下载器带不了自定义头：这条路必须无鉴权、只认签名。"""
    from app.core.media_signature import sign_media_url

    path = sign_media_url(external_asset)["path"]
    r = anon_client.get(path)
    assert r.status_code == 200
    assert r.content == b"\x00" * 32


def test_expired_signature_is_rejected(anon_client, external_asset):
    from app.core.media_signature import sign_media_url

    path = sign_media_url(external_asset, ttl=1)["path"]
    time.sleep(1.1)
    r = anon_client.get(path)
    assert r.status_code == 403


def test_tampered_asset_id_is_rejected(anon_client, external_asset):
    """改 asset_id 去偷别人的素材：签名绑死了 id，改了必然不匹配。"""
    from app.core.media_signature import sign_media_url

    path = sign_media_url(external_asset)["path"]
    forged = path.replace(f"/media/{external_asset}?", f"/media/{external_asset + 1}?")
    assert forged != path
    assert anon_client.get(forged).status_code == 403


def test_tampered_expiry_is_rejected(anon_client, external_asset):
    from app.core.media_signature import sign_media_url

    signed = sign_media_url(external_asset)
    forged = signed["path"].replace(f"exp={signed['expires_at']}", f"exp={signed['expires_at'] + 3600}")
    assert anon_client.get(forged).status_code == 403


def test_signature_does_not_accept_other_key_id(anon_client, external_asset):
    """签名里的 key_id 决定「谁拿到的」，换一个 key_id 必须失效（用于追泄露源）。"""
    from app.core.media_signature import sign_media_url

    path = sign_media_url(external_asset, key_id=7)["path"]
    assert anon_client.get(path).status_code == 200
    assert anon_client.get(path.replace("key=7", "key=8")).status_code == 403


# --------------------------------------------------------------------------- 契约资源


def test_contract_endpoint_is_plain_text_and_matches_module(client, write_headers):
    from app.core import understand_contract as contract

    r = client.get("/api/agent/understanding/contract", headers=write_headers)
    assert r.status_code == 200
    assert r.text == contract.render_agent_schema()
    assert "text/plain" in r.headers["content-type"]


def test_manifest_exposes_understand_group(client):
    body = client.get("/api/agent/manifest").json()
    names = {t["name"] for t in body["tools"]}
    assert {"claim_understanding", "submit_understanding_report"} <= names
    assert body["groups"]["understand"]["title"]
    assert "understand" in body["scopes"]
