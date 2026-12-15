"""M1：供应商密钥与地址绑定、probe 回收只针对失联任务。"""

from datetime import datetime, timedelta

from app.models import JobQueue
from app.services.model_access_service import ProviderBinding, key_fingerprint, normalize_base_url


def test_normalize_base_url_and_fingerprint():
    assert normalize_base_url("  https://api.example.com/v1/// ") == "https://api.example.com/v1"
    assert key_fingerprint("sk-abc") == key_fingerprint("sk-abc")
    assert key_fingerprint("sk-abc") != key_fingerprint("sk-def")
    assert len(key_fingerprint("sk-abc")) == 16
    assert "sk-abc" not in key_fingerprint("sk-abc")


def test_binding_allows_only_its_own_base_url_and_key():
    binding = ProviderBinding.build(1, "https://api.example.com/v1/", "sk-old")
    assert binding.provider_id == 1
    assert binding.allows_base_url("https://api.example.com/v1") is True
    assert binding.allows_base_url("https://api.example.com/v1/") is True
    assert binding.allows_base_url("https://evil.example/v1") is False
    assert binding.matches_key("sk-old") is True
    assert binding.matches_key("sk-new") is False


def test_reconcile_probes_leaves_fresh_queued_job_alone(client, session):
    fresh = JobQueue(
        job_type="probe_model",
        payload={"model_id": 1},
        status="queued",
        created_at=datetime.utcnow(),
    )
    old = datetime.utcnow() - timedelta(minutes=30)
    stale = JobQueue(
        job_type="probe_model",
        payload={"model_id": 2},
        status="queued",
        created_at=old,
        updated_at=old,
    )
    session.add_all([fresh, stale])
    session.commit()

    resp = client.post("/api/model-access/probes/reconcile")
    assert resp.status_code == 200, resp.text
    session.expire_all()
    assert session.get(JobQueue, fresh.id).status == "queued"
    assert session.get(JobQueue, stale.id).status == "error"
