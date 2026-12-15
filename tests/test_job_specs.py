"""任务契约注册表：载荷校验、去重身份、业务实体与告警键。"""

import pytest

from app.core import job_specs
from app.core import queue
from app.models import JobQueue


def test_validate_job_payload_requires_business_key():
    with pytest.raises(job_specs.JobPayloadError):
        job_specs.validate_job_payload("download", {})
    with pytest.raises(job_specs.JobPayloadError):
        job_specs.validate_job_payload("crawl", {})
    with pytest.raises(job_specs.JobPayloadError):
        job_specs.validate_job_payload("embed_assets", {"asset_ids": "not-a-list"})


def test_validate_job_payload_allows_workflow_extras_and_unknown_types():
    payload = {
        "asset_id": 3,
        "run_id": 9,
        "step": "transcribe",
        "any_extra": "kept",
    }
    assert job_specs.validate_job_payload("transcribe", payload) == payload
    # 未注册类型（历史遗留/测试假类型）不做形状限制。
    assert job_specs.validate_job_payload("legacy_job", {"whatever": 1}) == {"whatever": 1}


def test_sync_dedup_identity_ignores_force_and_field_order():
    a = job_specs.dedup_key("sync", {"subscription_id": 1, "force": False})
    b = job_specs.dedup_key("sync", {"force": False, "subscription_id": 1})
    c = job_specs.dedup_key("sync", {"subscription_id": 1, "force": True})
    other = job_specs.dedup_key("sync", {"subscription_id": 2, "force": False})
    assert a == b == c
    assert a != other


def test_embed_identity_tracks_cursor_and_force_and_normalizes_ids():
    all_base = job_specs.dedup_key("embed_assets", {"all": True, "cursor": 0, "force": False})
    next_page = job_specs.dedup_key("embed_assets", {"all": True, "cursor": 100, "force": False})
    forced = job_specs.dedup_key("embed_assets", {"all": True, "cursor": 0, "force": True})
    assert len({all_base, next_page, forced}) == 3

    a = job_specs.dedup_key("embed_assets", {"asset_ids": [2, 1]})
    b = job_specs.dedup_key("embed_assets", {"asset_ids": [1, 2]})
    c = job_specs.dedup_key("embed_assets", {"asset_ids": [1, 3]})
    assert a == b
    assert a != c


def test_business_entity_mapping_and_alert_key():
    assert job_specs.business_entity("download", {"asset_id": 7}, 99) == ("asset", "7")
    assert job_specs.business_entity("transcribe", {"asset_id": 7}, 99) == ("asset", "7")
    assert job_specs.business_entity("sync", {"subscription_id": 3}, 99) == ("subscription", "3")
    assert job_specs.business_entity("crawl", {"task_id": 4}, 99) == ("crawl_task", "4")
    assert job_specs.business_entity("probe_model", {"model_id": 5}, 99) == ("model", "5")
    # 未注册 / 缺业务键退回任务自身，避免把无关任务归成同一实体。
    assert job_specs.business_entity("legacy_job", {"x": 1}, 99) == ("job", "99")
    assert job_specs.business_entity("download", {}, 99) == ("job", "99")

    et1, id1 = job_specs.business_entity("embed_assets", {"asset_ids": [2, 1]}, 1)
    et2, id2 = job_specs.business_entity("embed_assets", {"asset_ids": [1, 2]}, 2)
    assert et1 == et2 == "embed_batch"
    assert id1 == id2
    assert job_specs.business_entity("embed_assets", {"asset_ids": [1, 3]}, 1)[1] != id1

    assert job_specs.alert_dedup_key("job_failed", "asset", "7") == "job_failed:asset:7"
    assert job_specs.alert_dedup_key("job_stale", "subscription", "3") == "job_stale:subscription:3"


def test_embed_continuation_jobs_do_not_dedup_into_parent(session):
    """全量分批续跑在父任务仍活跃时入队，不能命中父任务自己而静默停住。"""
    first = queue.enqueue(session, "embed_assets", {"all": True, "cursor": 0})
    second = queue.enqueue(session, "embed_assets", {"all": True, "cursor": 50})
    assert second.id != first.id
    again = queue.enqueue(session, "embed_assets", {"all": True, "cursor": 0})
    assert again.id == first.id
    assert session.query(JobQueue).filter_by(job_type="embed_assets").count() == 2


def test_enqueue_rejects_invalid_payload_before_inserting(session):
    with pytest.raises(job_specs.JobPayloadError):
        queue.enqueue(session, "download", {"wrong": 1})
    assert session.query(JobQueue).count() == 0

def test_download_dedup_identity_is_only_asset_id():
    """AST8：下载链接/清晰度/force 等展示与重试字段不参与任务身份。"""
    a = job_specs.dedup_key("download", {"asset_id": 7, "url": "https://a"})
    b = job_specs.dedup_key(
        "download", {"asset_id": 7, "url": "https://b", "quality": "1080p"}
    )
    c = job_specs.dedup_key("download", {"asset_id": 7, "force": True})
    other = job_specs.dedup_key("download", {"asset_id": 8})
    assert a == b == c
    assert a != other
