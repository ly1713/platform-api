"""订阅开关的语义收拢：每一类订阅都只有一个「同步」开关。

背景（真实缺陷）：``subscription`` 上有两个布尔字段——

- ``sync_videos``：要不要去平台拉这个博主的投稿；
- ``auto_download``：拉到新内容后要不要建 ``media_asset`` 并排下载任务。

两层开关对实现有意义，但对用户是**同一个意图**。只打开 ``sync_videos`` 会得到一个
看不见的中间态：内容写进了 ``content_item``，却没有 ``media_asset`` 行，而素材库
（``GET /api/assets``）是 ``MediaAsset JOIN ContentItem``，于是「同步成功，素材库里
什么都没有」。线上实测出现过 133 条这样的孤儿内容。

所以两个字段必须**同生同死**，由这里统一写，不允许任何调用方只写一个。

范围（2026-12-04 扩到收藏/稍后再看）：最初只收拢了博主订阅，因为孤儿内容里
71 条来自博主。补查发现剩下 62 条全部来自「我的收藏」（账号级收藏开关只写
``enabled``，从不写 ``auto_download``）——同一个病。账号级开关现在也走
:func:`set_sync_intent`，所以``收藏同步``与``稍后再看``打开即下载。

``sync_videos`` 仍只对博主有意义（它是「拉不拉博主投稿」的二级开关），收藏/稍后
再看的``sync_videos`` 保持原值不动，只写 ``auto_download``。
"""

from __future__ import annotations

from app.models import Subscription


def is_creator(sub: Subscription) -> bool:
    """博主订阅是唯一有「二级同步开关」的来源类型。"""
    return sub.source_type == "creator"


def set_sync_intent(sub: Subscription, *, on: bool) -> None:
    """把订阅的同步意图写成一个值：``on=True`` = 拉取并下载。

    所有来源类型都写 ``auto_download``（下载是共同的后果）。``sync_videos`` 只对
    博主有意义——收藏/稍后再看没有"要不要拉这一层"的第二个开关，它们的
    ``sync_videos`` 保持原值不动，免得凭空给它们加一层语义。
    """
    sub.auto_download = on
    if is_creator(sub):
        sub.sync_videos = on


def sync_intent_on(changes: dict) -> bool:
    """从一次局部更新里读出「这次是想开还是想关」。

    两个字段都出现且互相矛盾时（例如 ``{"sync_videos": true, "auto_download": false}``）
    取**开**：``auto_download`` 单独为真没有意义（不拉内容就无从下载），而
    ``sync_videos`` 为真则一定是用户要同步。宁可多下一个视频，也不要再造出一个
    用户看不见的孤儿内容。
    """
    return bool(changes.get("sync_videos") or changes.get("auto_download"))
