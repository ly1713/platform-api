import hashlib
from datetime import timedelta
from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect, select

from alembic import command
from app.models import ApiKey, KnowledgePair, utcnow

ROOT = "/api/knowledge"
PAIR = ROOT + "/pair"
EXCHANGE = PAIR + "/exchange"


def create(client, name="知识库只读连接"):
    result = client.post(PAIR, json={"name": name})
    assert result.status_code == 200, result.text
    return result.json()


def test_pair_exchange_creates_readonly_key_once(client, session):
    first = create(client)
    assert len(first["code"]) >= 32
    session.expire_all()
    row = session.scalar(select(KnowledgePair))
    assert row.code_hash == hashlib.sha256(first["code"].encode()).hexdigest()
    assert first["code"] not in (row.code_hash, row.name)
    assert row.used_at is None and row.key_id is None
    assert not session.scalar(select(ApiKey))

    result = client.post(EXCHANGE, json={"code": first["code"]})
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    data = result.json()
    assert data["scopes"] == ["knowledge"]
    assert data["api_key"].startswith("sk-")
    assert data["name"] == "知识库只读连接"
    auth = {"Authorization": "Bearer " + data["api_key"]}
    assert client.get(ROOT + "/capabilities", headers=auth).status_code == 200
    assert client.get("/api/assets", headers=auth).status_code in (401, 403)
    assert client.get("/api/ai/keys", headers=auth).status_code in (401, 403)

    session.expire_all()
    row = session.scalar(select(KnowledgePair))
    assert row.used_at is not None and row.key_id == data["id"]
    assert session.get(ApiKey, row.key_id).scopes == ["knowledge"]
    assert session.get(ApiKey, row.key_id).key_hash == hashlib.sha256(
        data["api_key"].encode()
    ).hexdigest()

    again = client.post(EXCHANGE, json={"code": first["code"]})
    assert again.status_code == 410
    assert len(list(session.scalars(select(ApiKey)))) == 1


def test_pair_requires_admin_and_valid_code(client, anon_client):
    assert anon_client.post(PAIR, json={"name": "x"}).status_code in (401, 403)
    read = client.post("/api/ai/keys", json={"name": "read", "scopes": ["read"]})
    assert read.status_code == 200, read.text
    denied = client.post(
        PAIR,
        json={"name": "x"},
        headers={"Authorization": "Bearer " + read.json()["api_key"]},
    )
    assert denied.status_code in (401, 403)
    assert client.post(PAIR, json={"name": "x", "extra": 1}).status_code == 422
    assert client.post(PAIR, json={"name": ""}).status_code == 422
    assert client.post(EXCHANGE, json={"code": "short"}).status_code == 422
    assert client.post(EXCHANGE, json={"code": "a" * 32}).status_code == 404
    assert (
        client.post(EXCHANGE, json={"code": "a" * 32, "extra": 1}).status_code == 422
    )


def test_expired_code_is_rejected(client, session):
    code = create(client)
    session.expire_all()
    row = session.scalar(select(KnowledgePair))
    row.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    assert client.post(EXCHANGE, json={"code": code["code"]}).status_code == 410
    session.expire_all()
    assert not session.scalar(select(ApiKey))
    assert session.scalar(select(KnowledgePair)).used_at is None


def test_expired_codes_are_purged_when_creating_next(client, session):
    code = create(client)
    session.expire_all()
    row = session.scalar(select(KnowledgePair))
    row.expires_at = utcnow() - timedelta(minutes=11)
    session.commit()
    create(client, "第二个")
    session.expire_all()
    rows = list(session.scalars(select(KnowledgePair)))
    assert len(rows) == 1
    assert rows[0].code_hash != hashlib.sha256(code["code"].encode()).hexdigest()


def test_knowledge_pair_migration(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    url = "sqlite:///" + str(tmp_path / "pair.db")
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, "0048")
        assert not inspect(engine).has_table("knowledge_pair")
        command.upgrade(cfg, "0049")
        assert inspect(engine).has_table("knowledge_pair")
        columns = {c["name"] for c in inspect(engine).get_columns("knowledge_pair")}
        assert {"code_hash", "expires_at", "used_at", "key_id"} <= columns
        command.downgrade(cfg, "0048")
        assert not inspect(engine).has_table("knowledge_pair")
    finally:
        engine.dispose()
