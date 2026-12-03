"""读 NAS 接口，验证 44 个模型能力是否已由能力表接管。"""
import os
import httpx
from collections import Counter

BASE = "http://192.168.2.4:9100"
with httpx.Client(timeout=180) as c:
    r = c.post(f"{BASE}/api/auth/login", json={"password": os.environ["NAS_PASSWORD"]})
    r.raise_for_status()
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    rows = c.get(f"{BASE}/api/model-access/models", headers=h).json()
    rows = rows if isinstance(rows, list) else rows.get("models") or []
    print("模型数:", len(rows))
    print("probe_status:", dict(Counter(m["probe_status"] for m in rows)))
    print("text source:", dict(Counter((m.get("capabilities") or {}).get("text", {}).get("source") for m in rows)))
    print("probe_error 非空数:", sum(1 for m in rows if m.get("probe_error")))
    print("replaced_probe 条数:", sum(
        1 for m in rows for cap in (m.get("capabilities") or {}).values()
        if isinstance(cap, dict) and cap.get("replaced_probe")))
    print()
    for key in ("claude-fable-5-2", "claude-sonnet-5-5", "kimi-k3",
                "qwen3.8-27b-uncensored", "glm-5.3", "omni"):
        found = [x for x in rows if x["model_key"] == key]
        if not found:
            print(f"{key:26} (不在本实例)")
            continue
        m = found[0]
        caps = m["capabilities"]
        t = caps.get("text") or {}
        print(f"{key:26} status={m['probe_status']:12} text={t.get('value')} src={t.get('source')}"
              f" img={(caps.get('image') or {}).get('value')} vid={(caps.get('video') or {}).get('value')}")
