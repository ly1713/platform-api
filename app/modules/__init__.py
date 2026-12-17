"""平台适配器包。import 即完成注册。"""

from app.modules import bilibili, crawl_platforms, douyin, reddit, wechat_mp, x, xhs, youtube  # noqa: F401
from app.modules.base import REGISTRY, get_adapter  # noqa: F401
