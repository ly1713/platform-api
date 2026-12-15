"""Single implementation for Compose model queries used by ops scripts."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Callable, Mapping

Runner = Callable[..., subprocess.CompletedProcess]


def _env(env: Mapping[str, str] | None) -> dict[str, str]:
    return dict(os.environ if env is None else env)


def compose_args(compose_file: str | None = None, *, profile_updater: bool = False):
    args = ["docker", "compose"]
    if compose_file:
        args += ["-f", compose_file]
    if profile_updater:
        args += ["--profile", "updater"]
    return args


def compose(
    *args: str,
    compose_file: str | None = None,
    profile_updater: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    timeout: int = 600,
    runner: Runner | None = None,
) -> subprocess.CompletedProcess:
    run = runner or subprocess.run
    return run(
        [*compose_args(compose_file, profile_updater=profile_updater), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_env(env),
        cwd=cwd,
        check=False,
    )


def compose_config(
    *,
    compose_file: str | None = None,
    profile_updater: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> dict:
    r = compose(
        "config",
        "--format",
        "json",
        compose_file=compose_file,
        profile_updater=profile_updater,
        env=env,
        cwd=cwd,
        runner=runner,
    )
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        return {}


def compose_volume_name(
    logical: str,
    *,
    compose_file: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> str:
    config = compose_config(compose_file=compose_file, env=env, cwd=cwd, runner=runner)
    entry = (config.get("volumes") or {}).get(logical) or {}
    name = str(entry.get("name") or "")
    if name:
        return name
    # Fallback for Compose versions that omit materialized names.
    project = str(config.get("name") or _env(env).get("COMPOSE_PROJECT_NAME") or "")
    if project:
        candidate = f"{project}_{logical}"
        run = runner or subprocess.run
        ls = run(
            ["docker", "volume", "ls", "--format", "{{.Name}}"],
            capture_output=True,
            text=True,
            timeout=60,
            env=_env(env),
            cwd=cwd,
            check=False,
        )
        if ls.returncode == 0 and candidate in str(ls.stdout).splitlines():
            return candidate
    run = runner or subprocess.run
    ls = run(
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        capture_output=True,
        text=True,
        timeout=60,
        env=_env(env),
        cwd=cwd,
        check=False,
    )
    if ls.returncode == 0:
        for line in str(ls.stdout).splitlines():
            if line.strip().endswith(f"_{logical}"):
                return line.strip()
    return ""


def compose_host_port(
    *,
    compose_file: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> str:
    env_map = _env(env)
    port = env_map.get("PLATFORM_PORT", "")
    if port:
        return port
    config = compose_config(compose_file=compose_file, env=env, cwd=cwd, runner=runner)
    ports = (((config.get("services") or {}).get("platform-api") or {}).get("ports") or [])
    for entry in ports:
        if entry.get("target") == 9100 and entry.get("published"):
            return str(entry["published"])
    return "9100"


def compose_service_env(
    service: str,
    key: str,
    fallback: str = "",
    *,
    compose_file: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> str:
    config = compose_config(compose_file=compose_file, env=env, cwd=cwd, runner=runner)
    env_map = (((config.get("services") or {}).get(service) or {}).get("environment") or {})
    value = env_map.get(key)
    if value is None or value == "":
        return fallback
    return str(value)


def compose_app_version(
    *,
    compose_file: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> str:
    config = compose_config(compose_file=compose_file, env=env, cwd=cwd, runner=runner)
    image = str((((config.get("services") or {}).get("platform-api") or {}).get("image") or ""))
    if not image:
        return ""
    last = image.rsplit("/", 1)[-1]
    if ":" not in last:
        return "latest"
    return last.rsplit(":", 1)[1]


def resolve_updater_image(
    version: str,
    *,
    compose_file: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> str:
    """Resolve the updater image for ``version`` **with** the updater profile.

    ``platform-updater`` lives under ``profiles: [updater]``; without
    ``--profile updater`` Compose omits the service from ``config`` and the
    image looks empty, which used to make the updater-image probe always fail.
    Both version variables are overridden so a pinned old updater tag in
    ``.env`` cannot make the probe test the wrong tag.
    """
    env_map = _env(env)
    if version:
        env_map["PLATFORM_VERSION"] = version
        env_map["PLATFORM_UPDATER_VERSION"] = version
    config = compose_config(
        compose_file=compose_file,
        profile_updater=True,
        env=env_map,
        cwd=cwd,
        runner=runner,
    )
    return str(
        (((config.get("services") or {}).get("platform-updater") or {}).get("image") or "")
    ).strip()


def updater_image_available(
    version: str,
    *,
    compose_file: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike | None = None,
    runner: Runner | None = None,
) -> bool:
    ref = resolve_updater_image(
        version, compose_file=compose_file, env=env, cwd=cwd, runner=runner
    )
    if not ref:
        return False
    run = runner or subprocess.run
    probe = run(
        ["docker", "manifest", "inspect", ref],
        capture_output=True,
        text=True,
        timeout=120,
        env=_env(env),
        cwd=cwd,
        check=False,
    )
    return probe.returncode == 0
