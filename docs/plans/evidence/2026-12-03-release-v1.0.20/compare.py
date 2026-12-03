"""核对：升级后有没有任何能力被判成「从能用变不能用」（倒退）。"""
import json, os
import httpx
from collections import Counter
B='docs/plans/evidence/2026-12-03-release-v1.0.20/'
before={}
for line in open(B+'before-models.psv', encoding='utf-8'):
    if not line.strip(): continue
    k, st, caps = line.rstrip('\n').split('|', 2)
    before[k]=json.loads(caps)

with httpx.Client(timeout=180) as c:
    tok=c.post("http://192.168.2.4:9100/api/auth/login", json={"password": os.environ["NAS_PASSWORD"]}).json()["token"]
    rows=c.get("http://192.168.2.4:9100/api/model-access/models",
               headers={"Authorization":f"Bearer {tok}"}).json()
rows = rows if isinstance(rows, list) else rows.get("models") or []
after={m["model_key"]: (m.get("capabilities") or {}) for m in rows}

up=down=kept=0; downgrades=[]
for k, caps in before.items():
    a=after.get(k) or {}
    for name, cap in caps.items():
        av=(a.get(name) or {}).get("value")
        bv=cap.get("value")
        if bv is True and av is False:
            down+=1; downgrades.append(f"{k}.{name}: True -> False")
        elif bv is False and av is True:
            up+=1
        else:
            kept+=1
print(f"能力项总数 {sum(len(v) for v in before.values())}")
print(f"由不能 -> 能: {up}")
print(f"保持不变     : {kept}")
print(f"由能 -> 不能 : {down}")
for d in downgrades: print("  降级:", d)
print()
print("升级后 API 报告的能力值分布:",
      dict(Counter(str((c or {}).get('value')) for a in after.values() for c in a.values())))
