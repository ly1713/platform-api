"""updater 边车：共享密钥鉴权 + 版本白名单 + 后台编排 + 只重建 api/worker。

边车持有 docker socket，是升级系统里权限最高的组件，因此安全测试优先。
用注入的假引擎/假依赖测试，不真的动 docker。
"""

import time

import pytest
from fastapi.testclient import TestClient


class _FakeEngine:
    """假引擎：记录 start 调用，模拟后台任务。"""

    def __init__(self):
        self.started = []
        self.job = None
        self._busy = False

    def is_busy(self):
        return self._busy

    def start(self, version, from_version="", reversible=True, expected_commit=""):
        return self.execute(self.claim(
            version, from_version=from_version, reversible=reversible,
            expected_commit=expected_commit,
        ))

    def claim(self, version, from_version="", reversible=True, expected_commit=""):
        from app.updater.engine import UpgradeJob
        from app.updater.engine import UpgradeBusy

        if self.is_busy():
            raise UpgradeBusy("busy")

        self.job = UpgradeJob(version=version, from_version=from_version, status="success")
        return self.job

    def execute(self, job):
        self.started.append((job.version, job.from_version, job.reversible, job.expected_commit))
        return job

    def latest(self):
        return self.job


def _client(monkeypatch, *, token="s3cr3t", engine=None):
    import app.updater.service as updater_app
    from app.config import settings

    monkeypatch.setattr(settings, "updater_token", token, raising=False)
    monkeypatch.setattr(settings, "updater_url", "http://x", raising=False)
    eng = engine or _FakeEngine()
    monkeypatch.setattr(updater_app, "_engine", eng, raising=False)
    return TestClient(updater_app.app), eng


def test_requires_token(monkeypatch):
    """无/错密钥一律 401，不执行业务。"""
    client, eng = _client(monkeypatch)
    assert client.post("/upgrade", json={"version": "v1.0.0"}).status_code == 401
    assert client.post("/upgrade", json={"version": "v1.0.0"}, headers={"X-Updater-Token": "wrong"}).status_code == 401
    assert eng.started == []


def test_rejects_invalid_version(monkeypatch):
    """非法版本号 422，且绝不执行。"""
    client, eng = _client(monkeypatch)
    r = client.post("/upgrade", json={"version": "v1; rm -rf /"}, headers={"X-Updater-Token": "s3cr3t"})
    assert r.status_code == 422
    assert eng.started == []


def test_accepts_valid_version_returns_accepted(monkeypatch):
    """合法版本 + 正确密钥 → 200 且 accepted=true，后台启动一次。"""
    client, eng = _client(monkeypatch)
    r = client.post("/upgrade", json={"version": "v1.2.3"}, headers={"X-Updater-Token": "s3cr3t"})
    assert r.status_code == 200, r.text
    assert r.json().get("accepted") is True
    # 后台线程启动，稍等
    for _ in range(50):
        if eng.started:
            break
        time.sleep(0.01)
    assert eng.started and eng.started[0][0] == "v1.2.3"


def test_upgrade_uses_main_api_version_not_sidecar_version(monkeypatch):
    """边车不会随升级重建，from_version 必须来自主 API。"""
    import json
    import urllib.request

    client, eng = _client(monkeypatch)

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"app_version": "v1.0.9", "db_in_sync": True}).encode()

    seen = []

    def _urlopen(url, timeout):
        seen.append((url, timeout))
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    r = client.post("/upgrade", json={"version": "v1.0.10"}, headers={"X-Updater-Token": "s3cr3t"})

    assert r.status_code == 200, r.text
    assert r.json()["from_version"] == "v1.0.9"
    for _ in range(50):
        if eng.started:
            break
        time.sleep(0.01)
    assert eng.started == [("v1.0.10", "v1.0.9", True, "")]
    assert seen


def test_upgrade_reports_unknown_from_version_when_main_api_is_unreachable(monkeypatch):
    import urllib.request

    client, eng = _client(monkeypatch)

    def _urlopen(*_args, **_kwargs):
        raise OSError("not reachable")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    r = client.post("/upgrade", json={"version": "v1.0.10"}, headers={"X-Updater-Token": "s3cr3t"})

    assert r.status_code == 200, r.text
    assert r.json()["from_version"] == ""
    for _ in range(50):
        if eng.started:
            break
        time.sleep(0.01)
    assert eng.started == [("v1.0.10", "", True, "")]


def test_busy_returns_409(monkeypatch):
    """已有升级进行中 → 409。"""
    eng = _FakeEngine()
    eng._busy = True
    client, _ = _client(monkeypatch, engine=eng)
    r = client.post("/upgrade", json={"version": "v1.2.3"}, headers={"X-Updater-Token": "s3cr3t"})
    assert r.status_code == 409


def test_health_no_auth(monkeypatch):
    client, _ = _client(monkeypatch)
    assert client.get("/health").status_code == 200


def test_disabled_when_no_token(monkeypatch):
    """未配置密钥 → 服务视为未启用，拒绝所有升级。"""
    client, _ = _client(monkeypatch, token="")
    r = client.post("/upgrade", json={"version": "v1.2.3"}, headers={"X-Updater-Token": "x"})
    assert r.status_code in (401, 409)


def test_status_reports_job(monkeypatch):
    """进度查询返回 busy + job（无需密钥）。"""
    client, eng = _client(monkeypatch)
    eng.start("v9.9.9")
    s = client.get("/upgrade/status")
    assert s.status_code == 200
    body = s.json()
    assert body["job"]["version"] == "v9.9.9"
    assert body["job"]["status"] == "success"


def test_status_empty_before_any_upgrade(monkeypatch):
    client, _ = _client(monkeypatch)
    s = client.get("/upgrade/status")
    assert s.status_code == 200
    assert s.json()["job"] is None


# ---------------- 真实升级事故回归（2026-11-16 NAS v1.0.9→v1.0.11） ----------------
# 边车把 docker-compose.yml 以**单文件** bind mount 挂进来。宿主用「写临时文件 +
# rename」改写后，容器仍读旧 inode 的冻结快照，里面指向已退役的 ghcr.io/lianying1716。
# 于是 pull 稳定 denied、重建与回滚都指向不存在的镜像，服务被停掉且回不来。


def _completed(returncode=0, stdout="", stderr=""):
    import subprocess

    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_pin_writes_updater_version_when_its_image_exists(monkeypatch, tmp_path):
    """目标版本有配套边车镜像时，pin 必须把 `PLATFORM_UPDATER_VERSION` 一起写。

    不写的话 compose 里 `${PLATFORM_UPDATER_VERSION:-${PLATFORM_VERSION}}` 会一直
    用 .env 里那条旧值，边车停在几个版本前——2026-12-03 起连续六次踩到。
    """
    import app.updater.service as svc

    env = tmp_path / ".env"
    env.write_text("PLATFORM_VERSION=v1.0.17\nPLATFORM_UPDATER_VERSION=v1.0.11\n", encoding="utf-8")
    monkeypatch.setattr(svc, "_ENV_FILE", str(env))
    monkeypatch.setattr(svc, "_updater_image_available", lambda _v: True)

    assert svc._do_pin("v1.0.18")["ok"] is True
    text = env.read_text(encoding="utf-8")
    assert "PLATFORM_VERSION=v1.0.18" in text
    assert "PLATFORM_UPDATER_VERSION=v1.0.18" in text


def test_pin_leaves_updater_version_when_its_image_is_missing(monkeypatch, tmp_path):
    """没有配套边车镜像时**不许**跟着写：会把边车钉到不存在的 tag。

    后果比不升级更重——边车起不来，网页一键升级入口直接消失，而用户看不出是自己
    哪一步做的。回溯旧版、镜像仓库迁移都会走到这条路径。
    """
    import app.updater.service as svc

    env = tmp_path / ".env"
    env.write_text("PLATFORM_VERSION=v1.0.17\nPLATFORM_UPDATER_VERSION=v1.0.11\n", encoding="utf-8")
    monkeypatch.setattr(svc, "_ENV_FILE", str(env))
    monkeypatch.setattr(svc, "_updater_image_available", lambda _v: False)

    out = svc._do_pin("v1.0.18")
    assert out["ok"] is True
    assert out["updater_pinned"] is False
    text = env.read_text(encoding="utf-8")
    assert "PLATFORM_VERSION=v1.0.18" in text
    assert "PLATFORM_UPDATER_VERSION=v1.0.11" in text  # 原值不动


def test_updater_image_probe_requests_the_updater_profile(monkeypatch):
    """探测必须带 `--profile updater`，否则永远探不到边车服务。

    回归背景（2026-12-09 NAS 实测）：边车服务挂在 profile `updater` 下，
    `docker compose config` **默认不展开** profile 服务，输出里没有
    `platform-updater` → 解出空 image → 探测恒为 False → 日志报
    「目标版本 v1.0.30 没有配套边车镜像」，而该 tag 在 GHCR 上明明存在。
    后果是 pin 静默放弃写边车版本，边车永远停在旧版——正是本次要修的 bug。
    """
    import app.updater.service as svc

    seen = {}

    def fake_compose(*args, env=None, **_kw):
        seen["args"] = args
        return _completed(
            0,
            '{"services": {"platform-updater": {"image": "ghcr.io/x/y-updater:v1.0.30"}}}',
        )

    monkeypatch.setattr(svc, "_compose", fake_compose)
    monkeypatch.setattr(svc.subprocess, "run", lambda *_a, **_k: _completed(0))

    svc._updater_image_available("v1.0.30")

    args = seen["args"]
    assert "--profile" in args and "updater" in args, f"缺 --profile updater：{args}"
    # profile 必须在子命令之前，否则 compose 把它当成 config 的参数。
    assert args.index("--profile") < args.index("config")


def test_updater_image_probe_overrides_the_pinned_old_tag(monkeypatch):
    """探测时必须把边车版本覆盖成目标版本，否则永远在探旧 tag。

    .env 里钉着 v1.0.25 时，compose 解析出的边车镜像就是 v1.0.25——探它当然存在，
    于是 pin 写着写着写了个空，边车照旧不动。这个 bug 只有把两个变量都覆盖才探得准。
    """
    import app.updater.service as svc

    seen = {}

    def fake_compose(*args, env=None, **_kw):
        seen["env"] = env or {}
        return _completed(
            0,
            '{"services": {"platform-updater": {"image": "ghcr.io/x/y-updater:v1.0.30"}}}',
        )

    probed = {}

    def fake_manifest(args, **_kw):
        probed["ref"] = args[-1]
        return _completed(0)

    monkeypatch.setattr(svc, "_compose", fake_compose)
    monkeypatch.setattr(svc.subprocess, "run", fake_manifest)

    assert svc._updater_image_available("v1.0.30") is True
    assert seen["env"].get("PLATFORM_UPDATER_VERSION") == "v1.0.30"
    assert probed["ref"] == "ghcr.io/x/y-updater:v1.0.30"


def test_pull_treats_skipped_as_success_when_image_present(monkeypatch):
    """多服务共享同一镜像时 compose 会 `Skipped`，只要镜像在本机就必须算成功。

    事故前 `_do_pull` 直接用 returncode，`denied` 固然该失败，但把 `Skipped`
    这类良性输出也一并当信号，会让判定变得取决于 stderr 长什么样。
    """
    import app.updater.service as svc

    monkeypatch.setattr(svc, "_present_services", lambda: ["platform-api", "platform-worker"])
    monkeypatch.setattr(svc, "_compose_images", lambda *_a, **_k: ["ghcr.io/x/y:v1.0.11"])
    monkeypatch.setattr(svc, "_image_exists_locally", lambda _ref: True)
    monkeypatch.setattr(svc, "_stale_compose_hint", lambda _v: "")
    monkeypatch.setattr(
        svc, "_compose",
        lambda *_a, **_k: _completed(0, "platform-api Skipped - already being pulled\n", ""),
    )
    assert svc._do_pull("v1.0.11")["ok"] is True


def test_pull_fails_when_target_image_absent(monkeypatch):
    """compose 退出 0 但目标镜像并不在本机，不能当成拉取成功。"""
    import app.updater.service as svc

    monkeypatch.setattr(svc, "_present_services", lambda: ["platform-api"])
    monkeypatch.setattr(svc, "_compose_images", lambda *_a, **_k: ["ghcr.io/x/y:v1.0.11"])
    monkeypatch.setattr(svc, "_image_exists_locally", lambda _ref: False)
    monkeypatch.setattr(svc, "_stale_compose_hint", lambda _v: "")
    monkeypatch.setattr(svc, "_compose", lambda *_a, **_k: _completed(0))
    out = svc._do_pull("v1.0.11")
    assert out["ok"] is False


def test_pull_failure_attaches_stale_compose_diagnosis(monkeypatch):
    """拉取失败且 compose 与运行中容器不同仓库时，把「过期 compose」写进错误。

    诊断必须在 pull 之后追加，不能提前拦截：用户主动把镜像仓库从 A 迁到 B 时，
    配置与运行中的容器本来就不同，提前拦会把正常迁移误判成故障。
    """
    import app.updater.service as svc

    monkeypatch.setattr(svc, "_present_services", lambda: ["platform-api", "platform-worker"])
    monkeypatch.setattr(svc, "_compose_images", lambda *_a, **_k: ["ghcr.io/x/y:v1.0.11"])
    monkeypatch.setattr(svc, "_image_exists_locally", lambda _ref: False)
    monkeypatch.setattr(svc, "_stale_compose_hint", lambda _v: "过期 compose：请重启边车")
    monkeypatch.setattr(
        svc, "_compose", lambda *_a, **_k: _completed(1, "", "Error response from daemon: denied")
    )
    out = svc._do_pull("v1.0.11")
    assert out["ok"] is False
    assert "denied" in out["error"] and "过期 compose" in out["error"]


def test_pull_success_ignores_repo_migration(monkeypatch):
    """镜像拉取成功时不得因为「仓库名变了」而报错——那是用户主动迁移。"""
    import app.updater.service as svc

    monkeypatch.setattr(svc, "_present_services", lambda: ["platform-api"])
    monkeypatch.setattr(svc, "_compose_images", lambda *_a, **_k: ["ghcr.io/new/repo:v1.0.11"])
    monkeypatch.setattr(svc, "_image_exists_locally", lambda _ref: True)
    monkeypatch.setattr(svc, "_stale_compose_hint", lambda _v: "不应被调用")
    monkeypatch.setattr(svc, "_compose", lambda *_a, **_k: _completed(0))
    assert svc._do_pull("v1.0.11")["ok"] is True


def test_recreate_refuses_when_image_absent(monkeypatch):
    """重建前镜像不在本机 → 保持现有容器不动，绝不先停再失败。"""
    import app.updater.service as svc

    monkeypatch.setattr(svc, "_present_services", lambda: ["platform-api"])
    monkeypatch.setattr(svc, "_compose_images", lambda *_a, **_k: ["ghcr.io/x/y:v1.0.11"])
    monkeypatch.setattr(svc, "_image_exists_locally", lambda _ref: False)
    called = []
    monkeypatch.setattr(svc, "_compose", lambda *a, **k: called.append(a) or _completed(0))
    out = svc._do_recreate("v1.0.11")
    assert out["ok"] is False and "不在本机" in out["error"]
    assert called == [], "镜像缺失时不能执行 compose up（那会先停掉现有容器）"


def test_rollback_keeps_service_when_target_image_unavailable(monkeypatch):
    """回滚目标镜像拉不到时，明确报告「现有容器未改动」，而不是停服后失败。"""
    import app.updater.service as svc

    monkeypatch.setattr(svc, "_present_services", lambda: ["platform-api"])
    monkeypatch.setattr(svc, "_compose_images", lambda *_a, **_k: ["ghcr.io/x/y:v1.0.9"])
    monkeypatch.setattr(svc, "_image_exists_locally", lambda _ref: False)
    calls = []

    def _compose(*args, **_kwargs):
        calls.append(args)
        return _completed(1, "", "Error response from daemon: denied")

    monkeypatch.setattr(svc, "_compose", _compose)
    out = svc._do_rollback("v1.0.9")
    assert out["ok"] is False
    assert "现有容器未改动" in out["error"]
    assert all(args[0] != "up" for args in calls), "目标镜像不可用时不得执行 compose up"
