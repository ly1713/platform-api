"""Deployment settings must reach the processes that consume them.

These tests use Compose's own resolver rather than searching YAML text.  A key
that appears in a service block but is overwritten by a literal value is still a
broken deployment, and only the resolved model catches that class of regression.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent


def _compose_config(extra_env: dict[str, str], *, profiles: bool = False) -> dict:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not installed")
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("PLATFORM_") or key == "COMPOSE_PROJECT_NAME":
            env.pop(key, None)
    env.update(extra_env)
    args = ["docker", "compose"]
    if profiles:
        args += ["--profile", "updater"]
    args += ["config", "--format", "json"]
    result = subprocess.run(
        args,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_updater_image_tag_can_be_pinned_apart_from_platform_version():
    """边车镜像 tag 必须能独立于 PLATFORM_VERSION 钉住。

    边车按设计不随升级重建，和主版本号没有必须一致的约束；一旦目标版本没有配套
    的边车镜像（回溯钉版、镜像命名空间迁移），跟随默认值会让边车 `manifest
    unknown` 起不来，一键升级入口直接消失。
    """
    followed = _compose_config({"PLATFORM_VERSION": "v1.0.9"}, profiles=True)
    assert followed["services"]["platform-updater"]["image"].endswith(":v1.0.9")

    pinned = _compose_config(
        {"PLATFORM_VERSION": "v1.0.9", "PLATFORM_UPDATER_VERSION": "v1.0.11"},
        profiles=True,
    )
    updater_image = pinned["services"]["platform-updater"]["image"]
    assert updater_image.endswith(":v1.0.11"), updater_image
    # 主服务仍然跟随 PLATFORM_VERSION——钉边车不能顺手改主服务。
    assert pinned["services"]["platform-api"]["image"].endswith(":v1.0.9")


def test_compose_passes_deployment_overrides_to_api_and_worker():
    config = _compose_config(
        {
            "COMPOSE_PROJECT_NAME": "customer-stack",
            "PLATFORM_PORT": "9201",
            "PLATFORM_UPDATE_REPO": "someone/fork",
            "PLATFORM_ACCOUNT_CHECK_INTERVAL": "42",
            "PLATFORM_WORKER_CONCURRENCY": "4",
            "PLATFORM_WHISPER_MODEL": "small",
            "PLATFORM_PLATFORM_PROXIES": '{"douyin":"none"}',
        }
    )

    api = config["services"]["platform-api"]
    worker = config["services"]["platform-worker"]
    assert config["name"] == "customer-stack"
    assert api["ports"][0]["published"] == "9201"
    assert api["ports"][0]["target"] == 9100
    assert api["environment"]["PLATFORM_UPDATE_REPO"] == "someone/fork"
    assert api["environment"]["PLATFORM_ACCOUNT_CHECK_INTERVAL"] == "42"
    assert worker["environment"]["PLATFORM_WORKER_CONCURRENCY"] == "4"
    assert worker["environment"]["PLATFORM_WHISPER_MODEL"] == "small"
    assert worker["environment"]["PLATFORM_PLATFORM_PROXIES"] == '{"douyin":"none"}'


def test_compose_passes_lane_slots_to_worker():
    """两条车道的槽位数必须能通过 compose 调到 worker 容器里。

    漏了这条的后果不是报错，而是**用户改了 .env 却没生效**：容器里仍是 pydantic
    默认值，长转录照样饿死采集，而日志上什么都看不出来。
    """
    config = _compose_config(
        {
            "PLATFORM_WORKER_HEAVY_SLOTS": "2",
            "PLATFORM_WORKER_LIGHT_SLOTS": "6",
        }
    )
    env = config["services"]["platform-worker"]["environment"]
    assert env["PLATFORM_WORKER_HEAVY_SLOTS"] == "2"
    assert env["PLATFORM_WORKER_LIGHT_SLOTS"] == "6"


def test_compose_database_credentials_are_structured_and_shared():
    config = _compose_config(
        {
            "PLATFORM_DB_USER": "alice",
            "PLATFORM_DB_PASSWORD": "p@ss:word/",
            "PLATFORM_DB_NAME": "archive",
        }
    )
    for service in ("platform-api", "platform-worker"):
        env = config["services"][service]["environment"]
        assert env["PLATFORM_DB_HOST"] == "db"
        assert env["PLATFORM_DB_PASSWORD"] == "p@ss:word/"
        assert env["PLATFORM_DB_NAME"] == "archive"
    assert config["services"]["db"]["environment"] == {
        "POSTGRES_USER": "alice",
        "POSTGRES_PASSWORD": "p@ss:word/",
        "POSTGRES_DB": "archive",
    }
    # The updater is profile-gated, so inspect its YAML fields directly.  Any
    # omission here makes the sidecar back up the wrong database after a user
    # renames their DB account.
    compose_text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    updater_block = compose_text.split("platform-updater:", 1)[1].split("platform-backup:", 1)[0]
    assert "POSTGRES_USER: ${PLATFORM_DB_USER:-platform}" in updater_block
    assert "POSTGRES_DB: ${PLATFORM_DB_NAME:-platform}" in updater_block


def test_structured_database_settings_encode_special_characters(monkeypatch):
    from sqlalchemy.engine import make_url

    from app.config import Settings

    monkeypatch.delenv("PLATFORM_DATABASE_URL", raising=False)
    monkeypatch.setenv("PLATFORM_CREDENTIAL_ENC_KEY", "unused")
    cfg = Settings(
        database_url="",
        db_host="db",
        db_port=5432,
        db_user="alice",
        db_password="p@ss:word/",
        db_name="archive",
    )
    parsed = make_url(cfg.resolved_database_url)
    assert parsed.username == "alice"
    assert parsed.password == "p@ss:word/"
    assert parsed.host == "db"
    assert parsed.database == "archive"


def test_raw_special_database_url_fails_with_actionable_configuration_error():
    from app.config import Settings

    cfg = Settings(
        database_url="postgresql+psycopg2://alice:p@ss:word/@db:5432/archive",
    )
    with pytest.raises(ValueError, match="URL 编码"):
        _ = cfg.resolved_database_url


def test_empty_compose_json_setting_uses_documented_default(monkeypatch):
    """Compose passes PLATFORM_PLATFORM_PROXIES='' when the user leaves it blank."""
    from app.config import Settings

    monkeypatch.setenv("PLATFORM_PLATFORM_PROXIES", "")
    cfg = Settings()
    assert cfg.platform_proxies == {}


def test_alembic_config_does_not_interpolate_encoded_password(tmp_path):
    from app.core.alembic_config import configured_url, make_config

    url = "postgresql+psycopg2://alice:p%40ss%3Aword%2F@db:5432/archive"
    cfg = make_config(ROOT, url)
    assert configured_url(cfg) == url
    assert cfg.get_main_option("sqlalchemy.url") == ""


def test_backup_volume_resolution_uses_compose_not_directory_name(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        "if [ \"$1 $2 $3 $4\" = 'compose config --format json' ]; then\n"
        "  printf '%s\\n' '{\"volumes\":{\"platform-data\":{\"name\":\"customer-stack_platform-data\"}}}'\n"
        "  exit 0\n"
        "fi\n"
        "if [ \"$1 $2\" = 'volume ls' ]; then exit 0; fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    script = (
        f'source "{ROOT / "scripts" / "lib" / "compose.sh"}"; '
        "compose_volume_name platform-data"
    )
    env = dict(os.environ, PATH=f"{bindir}:{os.environ.get('PATH', '')}")
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "customer-stack_platform-data"
    for script in ("backup.sh", "restore.sh"):
        text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
        assert 'basename "$ROOT"_platform-data' not in text


def test_local_install_installs_transcription_and_starts_worker():
    text = (ROOT / "scripts" / "install-local.sh").read_text(encoding="utf-8")
    assert "--extra transcribe" in text
    assert "command -v ffmpeg" in text
    assert "python -m app.workers.runner" in text
    assert "stargather-platform-worker.service" in text
    assert "com.stargather.platform-worker.plist" in text


def test_mcp_wizard_has_no_fake_default_directory():
    text = (ROOT / "web" / "src" / "pages" / "AiAccess.vue").read_text(encoding="utf-8")
    assert "/home/you/platform-api" not in text
    assert "const projectDir = computed(() => mcpProjectDir.value.trim())" in text
    assert "missingProjectDir.value" in text
    assert "cd ${projectDir.value}" in text


def test_upgrade_ui_sends_and_surfaces_expected_release_commit():
    text = (ROOT / "web" / "src" / "pages" / "Settings.vue").read_text(encoding="utf-8")
    assert "expected_commit: update.value.expected_commit" in text
    assert "无法确认发行提交" in text
    assert "提交 ${update.value.expected_commit.slice(0, 12)}" in text


def test_local_upgrade_uses_local_backup_and_installs_transcription():
    """Source upgrades delegate to app.ops.release (backup → stop → migrate → start).

    The shell scripts are thin wrappers around ``scripts/ops.py``; the old
    inline bash implementation was replaced so source and Docker installs share
    one state machine and one validation path.
    """
    upgrade = (ROOT / "scripts" / "upgrade.sh").read_text(encoding="utf-8")
    backup_local = (ROOT / "scripts" / "backup-local.sh").read_text(encoding="utf-8")
    restore_local = (ROOT / "scripts" / "restore-local.sh").read_text(encoding="utf-8")
    release = (ROOT / "app" / "ops" / "release.py").read_text(encoding="utf-8")
    backup_src = (ROOT / "app" / "ops" / "backup.py").read_text(encoding="utf-8")
    restore_src = (ROOT / "app" / "ops" / "restore.py").read_text(encoding="utf-8")

    assert 'exec python3 "$ROOT/scripts/ops.py" upgrade-local' in upgrade
    assert 'exec python3 "$ROOT/scripts/ops.py" upgrade-docker' in upgrade
    assert "MODE" in upgrade
    assert "platform-api-dev" not in upgrade
    assert 'exec python3 "$ROOT/scripts/ops.py" backup-local' in backup_local
    assert 'exec python3 "$ROOT/scripts/ops.py" restore-local' in restore_local

    assert "backup.backup_local(" in release
    assert "restore.restore_local" in release
    assert '"--extra"' in release and '"transcribe"' in release
    assert "sqlite_snapshot(" in backup_src
    assert "pg_dump" in backup_src
    assert "platform.db" in backup_src
    assert "verify_checksum" in restore_src
    assert "manifest.json" in restore_src
    assert "validate_data_tar" in restore_src
    assert "svc.stop()" in restore_src and "svc.start()" in restore_src


def test_docker_upgrade_pins_the_target_version_back_to_env():
    """命令行升级必须把目标版本写回 .env，否则下次 `up -d` 会静默降级。

    回归背景（2026-12-08 NAS）：用 `PLATFORM_VERSION=v1.0.28 docker compose up -d`
    升级，只靠临时环境变量生效，.env 停在 v1.0.27。之后任何一次裸
    `docker compose up -d`（宿主机重启、手工排障、watchdog 拉起）都会按 .env
    重建，**降级回会 OOM 的旧版**——修好的东西等于没修。网页一键升级早就会 pin
    （app/updater/versionstate.py），命令行路径漏了整整一版。

    状态机已统一到 app.ops.release.upgrade_docker：健康检查（版本 + db_in_sync）
    通过后才 upsert .env；边车镜像不存在时不能跟着写，否则会把边车钉到不存在的 tag。
    """
    upgrade = (ROOT / "scripts" / "upgrade.sh").read_text(encoding="utf-8")
    release = (ROOT / "app" / "ops" / "release.py").read_text(encoding="utf-8")
    assert 'exec python3 "$ROOT/scripts/ops.py" upgrade-docker' in upgrade
    body = release[release.index("def upgrade_docker(") :]
    assert body.index('steps.append("verify")') < body.index('steps.append("commit")')
    assert body.index('steps.append("commit")') < body.index(
        "envfile.upsert_env(env_path, updates)"
    )
    assert "compose.updater_image_available(" in body
    assert 'updates["PLATFORM_UPDATER_VERSION"] = target' in body
    assert "pin_env_version.py" not in upgrade


def test_local_upgrade_rebuilds_frontend_before_restarting():
    """Source upgrades build the new release (including the SPA) before stop.

    ``prepare_local_release`` runs git archive → uv sync → frontend build into
    the new release directory while the old version is still serving; only then
    does ``upgrade_local`` stop the old service, migrate and start the new one.
    """
    upgrade = (ROOT / "scripts" / "upgrade.sh").read_text(encoding="utf-8")
    release = (ROOT / "app" / "ops" / "release.py").read_text(encoding="utf-8")
    assert 'exec python3 "$ROOT/scripts/ops.py" upgrade-local' in upgrade
    prep = release[release.index("def prepare_local_release(") : release.index("def _detect_local_version(")]
    assert '"npx", "vite", "build"' in prep
    assert "--emptyOutDir" in prep
    assert 'static_dir / "index.html"' in prep
    body = release[release.index("def upgrade_local(") : release.index("def _truthy_health(")]
    assert body.index('steps.append("prepare")') < body.index("old_svc.stop()")
    assert body.index("old_svc.stop()") < body.index('steps.append("deploy")')
    assert body.index("_run_local_migrations(") < body.index('steps.append("verify")')
    assert body.index('steps.append("verify")') < body.index('steps.append("commit")')
    assert body.index('steps.append("commit")') < body.index("_switch_current(base, candidate)")
    assert "systemctl --user restart" not in upgrade


def test_installer_builds_frontend_to_staging_before_swapping():
    install = (ROOT / "scripts" / "install-local.sh").read_text(encoding="utf-8")
    assert "npx vite build --outDir \"$STATIC_STAGE\"" in install
    assert "mv \"$STATIC_STAGE\" app/static" in install
    assert install.index("npx vite build") < install.index("mv \"$STATIC_STAGE\" app/static")


def test_static_swap_traps_do_not_delete_the_new_bundle(tmp_path):
    """The EXIT trap must only remove staging, never the swapped-in app/static."""
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script = tmp_path / "swap.sh"
    script.write_text(
        "set -euo pipefail\n"
        "ROOT=\"$1\"\n"
        "cd \"$ROOT\"\n"
        "STATIC_STAGE=\"$(mktemp -d \"$ROOT/.app-static-XXXXXX\")\"\n"
        "STATIC_BACKUP=\"$ROOT/.app-static-backup-$$\"\n"
        "cleanup_static() { rm -rf \"$STATIC_STAGE\"; }\n"
        "trap cleanup_static EXIT\n"
        "printf new > \"$STATIC_STAGE/index.html\"\n"
        "if [ -e app/static ]; then mv app/static \"$STATIC_BACKUP\"; fi\n"
        "mv \"$STATIC_STAGE\" app/static\n"
        "rm -rf \"$STATIC_BACKUP\"\n"
        "STATIC_BACKUP=\"\"\n"
        "trap - EXIT\n"
        "unset STATIC_STAGE\n"
        "exit 0\n",
        encoding="utf-8",
    )
    root = tmp_path / "repo"
    (root / "app" / "static").mkdir(parents=True)
    (root / "app" / "static" / "index.html").write_text("old", encoding="utf-8")
    result = subprocess.run(["bash", str(script), str(root)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert (root / "app" / "static" / "index.html").read_text(encoding="utf-8") == "new"


def test_local_install_help_documents_env_file_and_quotes_paths():
    text = (ROOT / "scripts" / "install-local.sh").read_text(encoding="utf-8")
    assert "PLATFORM_LOCAL_ENV_FILE" in text.split("set -euo pipefail", 1)[0]
    assert "printf '      API" in text
    assert 'set -a; . %q' in text


def test_local_restore_validates_before_stopping_and_restores_sqlite_stage(tmp_path):
    """A restore must not take the service down before validating the archive."""
    import json
    import tarfile

    from app.ops import archive, restore

    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script = (ROOT / "scripts" / "restore-local.sh").read_text(encoding="utf-8")
    assert 'exec python3 "$ROOT/scripts/ops.py" restore-local' in script
    source = (ROOT / "app" / "ops" / "restore.py").read_text(encoding="utf-8")
    body = source[source.index("def restore_local(") : source.index("def _volume_script(")]
    assert body.index("validate_data_tar(data_tar)") < body.index("svc.stop()")
    assert body.index("svc.stop()") < body.index("started_new = True")
    assert 'stage / "platform.db"' in body

    env_file = tmp_path / ".env.local-install"
    env_file.write_text("PLATFORM_PORT=9100\n", encoding="utf-8")
    pkg = tmp_path / "incomplete.tar.gz"
    with tarfile.open(pkg, "w:gz") as tar:
        manifest = tmp_path / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": "v1.0.0",
                    "database": "sqlite",
                    "includes": ["platform.db"],
                }
            ),
            encoding="utf-8",
        )
        tar.add(manifest, arcname="manifest.json")
    archive.write_checksum(pkg)

    class FakeServices:
        stopped = False
        started = False

        def load_env(self):
            return {
                "PLATFORM_DATA_DIR": str(tmp_path / "data"),
                "PLATFORM_DATABASE_URL": f"sqlite:///{tmp_path / 'data' / 'platform.db'}",
            }

        def stop(self):
            self.stopped = True

        def start(self):
            self.started = True

    svc = FakeServices()
    with pytest.raises(restore.RestoreError, match="data.tar.gz"):
        restore.restore_local(
            tmp_path,
            pkg,
            env_file=env_file,
            services=svc,
            wait_timeout=0.1,
            wait_interval=0.01,
        )
    assert svc.stopped is False, "校验失败前不得停服"
    assert svc.started is False


def test_local_runtime_rejects_occupied_port_and_detaches_processes(tmp_path):
    """Runtime controls live in app/ops/services.py (portable, stdlib only).

    Occupied port must be refused (otherwise the health probe can be answered
    by an unrelated service), and child processes must start in a new session
    so they survive the installer shell without ``setsid`` (absent on macOS).
    """
    from app.ops import services

    wrapper = (ROOT / "scripts" / "lib" / "local-install.sh").read_text(encoding="utf-8")
    assert "ops.py" in wrapper
    for subcommand in ("local-kind", "local-stop", "local-start"):
        assert f" {subcommand} --root" in wrapper
    source = (ROOT / "app" / "ops" / "services.py").read_text(encoding="utf-8")
    assert "start_new_session=True" in source
    assert "拒绝启动" in source
    assert "port_in_use" in source

    env_file = tmp_path / ".env.local-install"
    data_dir = tmp_path / "data"
    env_file.write_text(
        f"PLATFORM_HOST=127.0.0.1\nPLATFORM_PORT=54381\nPLATFORM_DATA_DIR={data_dir}\n",
        encoding="utf-8",
    )

    class Proc:
        returncode = 1
        stdout = b""
        stderr = b""

    def pid_kind_runner(args, **kwargs):
        return Proc()

    called = []

    def fake_popen(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("occupied port must not spawn processes")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(services, "port_in_use", lambda host, port: True)
        svc = services.LocalServices(
            tmp_path,
            env_file=env_file,
            runner=pid_kind_runner,
            popen=fake_popen,
            environ={},
            sleep=lambda _: None,
        )
        with pytest.raises(services.ServiceError, match="拒绝启动"):
            svc.start()
    assert called == []

    class FakeProcess:
        pid = 4242

    spawned = []

    def fake_popen_ok(args, **kwargs):
        spawned.append((list(args), kwargs))
        return FakeProcess()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(services, "port_in_use", lambda host, port: False)
        mp.setattr(services, "_pid_exists", lambda pid: True)
        mp.setattr(services, "pid_is_ours", lambda pid, expected, **kw: True)
        svc = services.LocalServices(
            tmp_path,
            env_file=env_file,
            runner=pid_kind_runner,
            popen=fake_popen_ok,
            environ={},
            sleep=lambda _: None,
        )
        result = svc.start()
    assert result["ok"] is True
    assert len(spawned) == 2
    commands = [args for args, _ in spawned]
    assert any("uvicorn" in " ".join(args) for args in commands)
    assert any("app.workers.runner" in " ".join(args) for args in commands)
    assert all(kwargs.get("start_new_session") is True for _, kwargs in spawned)


def test_release_workflow_runs_transcription_smoke_before_release_publish():
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    # Use the step name, not the explanatory comment at the job header.
    smoke = workflow.index("- name: 镜像内真实转录 smoke")
    release = workflow.index("- name: 创建 GitHub Release")
    assert smoke < release
    assert workflow.index("- name: 构建 amd64 候选镜像（暂不推送）") < smoke
    assert "push: false" in workflow[:smoke]
    assert "model.transcribe" in workflow[smoke:release]


def test_release_updater_uses_the_digest_of_the_built_main_image():
    """The sidecar base must be byte-identical to the image built in this run.

    `${github.ref_name}` is a Git ref, not necessarily the semver tag emitted by
    metadata-action.  Reference the manifest digest instead of assuming they
    are the same string.
    """
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "id: digest" in workflow
    assert "steps.build.outputs.digest" in workflow
    assert "BASE_IMAGE=${{ steps.digest.outputs.image }}" in workflow
    assert "BASE_IMAGE=${{ env.IMAGE }}:${{ github.ref_name }}" not in workflow
    assert "id: build_updater" in workflow
    assert "steps.build_updater.outputs.digest" in workflow


def test_dockerfile_pins_the_uv_installer_version():
    """Rebuilding a commit must not pick up a new environment builder."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ghcr.io/astral-sh/uv:latest" not in dockerfile
    assert "ghcr.io/astral-sh/uv:0.13.4" in dockerfile
