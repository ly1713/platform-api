"""Unified health probe: HTTP 200 + expected version + synced database.

The old scripts only checked ``curl -fsS`` (HTTP 200).  During an upgrade the
old container can still answer 200 after the new image failed to start, or the
API can be up while migrations are pending.  The version endpoint exposes
``app_version`` and ``db_in_sync`` precisely so callers can distinguish those.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

VERSION_PATH = "/api/system/version"


class HealthError(RuntimeError):
    """The service did not reach the expected version/state in time."""


def probe(base_url: str, *, timeout: float = 5.0) -> dict:
    """Read the structured version endpoint once.

    Returns a dict with ``reachable``/``status``/``app_version``/... instead of
    raising: callers (updater engine, scripts) want evidence for their logs.
    Uses ``urllib.request.urlopen`` (not imported by name) so tests can
    monkeypatch the standard-library function.
    """
    url = base_url
    if not url.endswith(VERSION_PATH):
        url = url.rstrip("/") + VERSION_PATH
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            if status != 200:
                return {"reachable": False, "status": status}
            body = json.loads(resp.read().decode("utf-8") or "{}")
            return {
                "reachable": True,
                "status": 200,
                "app_version": str(body.get("app_version") or ""),
                "git_commit": str(body.get("git_commit") or ""),
                "db_in_sync": body.get("db_in_sync") is True,
                "db_revision": body.get("db_revision") or "",
                "db_head": body.get("db_head") or "",
            }
    except Exception as exc:  # noqa: BLE001 - unreachable/parse error is just evidence
        return {"reachable": False, "error": str(exc) or "version endpoint unreachable"}


def health_is_target(probe_result, version: str, expected_commit: str = "") -> bool:
    """Decide whether a health probe proves *the target* version is serving.

    Accepts a structured dict (preferred) and a plain bool for older injected
    probes/tests.  A 200 from the old container must never pass.
    """
    if isinstance(probe_result, bool):
        return probe_result
    if not isinstance(probe_result, dict):
        return False
    if not probe_result.get("reachable", True):
        return False
    version_ok = (
        str(probe_result.get("app_version") or "") == str(version)
        and probe_result.get("db_in_sync") is True
    )
    if not version_ok:
        return False
    if not expected_commit:
        return True
    actual = str(probe_result.get("git_commit") or "").strip()
    expected = str(expected_commit).strip()
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", actual):
        return False
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", expected):
        return False
    return bool(actual) and (actual.startswith(expected[:12]) or expected.startswith(actual[:12]))


def check(
    base_url: str,
    expected_version: str = "",
    *,
    expected_commit: str = "",
    timeout: float = 5.0,
) -> dict:
    """Return the probe result when healthy; raise :class:`HealthError` otherwise.

    With ``expected_version`` the probe must report that exact version (and
    optionally commit) with ``db_in_sync is True``.  With an empty expected
    version only reachability + synced DB are required (used by restore, which
    restores data rather than swapping code).
    """
    result = probe(base_url, timeout=timeout)
    if expected_version:
        ok = health_is_target(result, expected_version, expected_commit)
    else:
        ok = (
            result.get("reachable") is True
            and result.get("status") == 200
            and result.get("db_in_sync") is True
        )
    if not ok:
        raise HealthError(
            f"健康检查未通过（期望版本 {expected_version or '任意'}）：{result}"
        )
    return result


def wait_healthy(
    base_url: str,
    expected_version: str = "",
    *,
    expected_commit: str = "",
    timeout: float = 90.0,
    interval: float = 2.0,
    sleep=time.sleep,
) -> dict:
    """Poll until :func:`check` succeeds or the deadline passes."""
    deadline = time.monotonic() + max(0.0, timeout)
    last: dict | None = None
    while True:
        last = probe(base_url)
        if expected_version:
            ok = health_is_target(last, expected_version, expected_commit)
        else:
            ok = (
                last.get("reachable") is True
                and last.get("status") == 200
                and last.get("db_in_sync") is True
            )
        if ok:
            return last
        if time.monotonic() >= deadline:
            raise HealthError(
                f"服务在 {timeout:.0f} 秒内未就绪（期望版本 {expected_version or '任意'}）：{last}"
            )
        sleep(interval)
