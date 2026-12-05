"""视频理解执行器配置接口：与拆解各写各的，不许互相覆盖。"""

from sqlalchemy import select

from app.models import SystemSetting


def _rows(db) -> dict[str, str]:
    return {s.key: s.value for s in db.scalars(select(SystemSetting)).all()}


def test_defaults_are_internal_and_fallback_off(client, session):
    out = client.get("/api/system/understand-settings")
    assert out.status_code == 200
    body = out.json()
    # 默认 internal、兜底关：视频理解兜底要重新压一遍视频（实测 313 秒），
    # 默认打开等于替用户决定「悄悄烧算力」。
    assert body["executor"] == "internal"
    assert body["internal_fallback"] is False
    assert body["claim_lease_min"] == 30
    assert body["max_attempts"] == 3


def test_put_writes_executor_and_reads_back(client, session):
    out = client.put("/api/system/understand-settings", json={"executor": "off"})
    assert out.status_code == 200
    assert out.json()["settings"]["executor"] == "off"
    assert _rows(session)["understand_executor"] == "off"
    assert client.get("/api/system/understand-settings").json()["executor"] == "off"


def test_put_rejects_unknown_executor(client, session):
    out = client.put("/api/system/understand-settings", json={"executor": "nobody"})
    assert out.status_code == 422
    # 全量校验再落库：一次非法请求不许把别的字段写进去。
    assert "understand_executor" not in _rows(session)


def test_put_does_not_touch_breakdown_settings(client, session):
    """两条写路径必须独立：改理解不能顺手改掉拆解的执行器。"""
    client.put("/api/system/understand-settings", json={"executor": "off"})
    rows = _rows(session)
    assert "breakdown_executor" not in rows or rows["breakdown_executor"] != "off"


def test_put_bounds_are_enforced(client, session):
    assert client.put(
        "/api/system/understand-settings", json={"claim_lease_min": 0}
    ).status_code == 422
    assert client.put(
        "/api/system/understand-settings", json={"max_attempts": 0}
    ).status_code == 422
    assert client.put(
        "/api/system/understand-settings", json={"internal_fallback": "yes"}
    ).status_code == 422


def test_switch_changes_dispatch_decision(client, session):
    """配置写进去要真的改变判定，而不是只躺在表里。"""
    from app.services.understand_dispatch import EXTERNAL, SKIP, decide

    client.put("/api/system/understand-settings", json={"executor": "external"})
    session.expire_all()
    # 外派不需要平台有模型：这是 external 排在「缺模型」之前的意义。
    assert decide(session, 1).kind == EXTERNAL

    client.put("/api/system/understand-settings", json={"executor": "off"})
    session.expire_all()
    decision = decide(session, 1)
    assert decision.kind == SKIP
    assert decision.reason == "executor_off"
