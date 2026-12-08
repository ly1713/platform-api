"""版本号白名单正则——零依赖，供 CLI 脚本与运行时共用。

单独拆出来只为一件事：``scripts/pin_env_version.py`` 要在**宿主机**上跑
（升级脚本的环境，没装项目依赖），不能让一次版本校验拖着 httpx 等运行时依赖。
正则本身只有一处定义，避免「校验规则分叉」——那种分叉会让 CLI 写进 .env 一个
网页升级路径拒绝接受的版本串。
"""

from __future__ import annotations

import re

# 仅允许语义化版本：可选 v 前缀 + 数字段 + 可选预发布/构建元数据。
# 显式拒绝空格、分号、&、|、$、/ 等一切可能被 shell 解释或路径穿越的字符。
_VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?(?:\+[0-9A-Za-z.]+)?$")


def is_valid_version(value: str | None) -> bool:
    return bool(value) and bool(_VERSION_RE.match(value))
