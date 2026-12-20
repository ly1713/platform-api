"""抖音图文帖不能被当成视频下载。

真实缺陷（2026-12-05 全量补下载验收时抓到）：博主 JC的AI实验室 的
``7691245712365324398`` 是图文帖（``aweme_type=68``、``images=9``、``duration=0``），
它的 ``video.play_addr`` 指向的是**背景音乐**：

    $ curl -sI "<download_url>"
    content-type: audio/mp4
    content-length: 2605647

而 ``_aweme_to_item`` 一律写 ``content_type="video"``，于是同步把它当视频入库、
自动下载把它当视频下、worker 写下 ``download_status=done`` —— 磁盘上是 2.6MB 的
纯音频，素材库却显示「视频已下载」。

这会直接毁掉「全量 = 所有视频都下载」这个承诺：用户打开全量，等来的"下载完成"
里混着一堆只有配音的假视频。修复后图文帖标 ``image``：不进下载队列
（``sync_service`` 只在 ``content_type == "video"`` 时 ``_ensure_download``），
也不会被自动转录/理解当视频处理。
"""

import pytest

from app.modules.douyin import _aweme_to_item, _is_image_post


def _image_post(aweme_id="7691245712365324398", images=9):
    """图文帖的真实形状：有 images、video 里只有背景音乐 play_addr。"""
    return {
        "aweme_id": aweme_id,
        "aweme_type": 68,
        "media_type": 2,
        "desc": "一些好用的Codex提示词分享。#codex #agent",
        "create_time": 1790000000,
        "author": {"nickname": "JC的AI实验室", "sec_uid": "SEC_AUTHOR"},
        "images": [
            {"url_list": [f"https://p3.douyinpic.com/img{i}.jpeg"]} for i in range(images)
        ],
        "video": {
            "duration": 0,
            "play_addr": {"url_list": ["https://sf26-sign.douyinstatic.com/music.m4a"]},
            "cover": {"url_list": ["https://p3.douyinpic.com/cover.jpeg"]},
        },
        "music": {"play_url": {"url_list": ["https://sf11-cdn-tos.douyinstatic.com/obj/ies-music/x.mp3"]}},
        "statistics": {"digg_count": 355, "collect_count": 286, "share_count": 29},
    }


def _video_post(aweme_id="7696085598658614666"):
    return {
        "aweme_id": aweme_id,
        "aweme_type": 0,
        "media_type": 4,
        "desc": "如何消除AI幻觉",
        "create_time": 1790100000,
        "author": {"nickname": "JC的AI实验室", "sec_uid": "SEC_AUTHOR"},
        "video": {
            "duration": 80342,
            "play_addr": {"url_list": ["https://v11-weba.douyinvod.com/video/t1"]},
            "bit_rate": [
                {"bit_rate": 5000, "is_h265": 0,
                 "play_addr": {"url_list": ["https://v11-weba.douyinvod.com/video/best"]}},
            ],
            "cover": {"url_list": ["https://p3.douyinpic.com/cover.jpeg"]},
        },
        "statistics": {"digg_count": 100, "play_count": 2000},
    }


def test_image_post_is_detected_by_missing_video_stream():
    assert _is_image_post(_image_post()) is True
    assert _is_image_post(_video_post()) is False


def test_video_post_without_images_is_not_an_image_post():
    aw = _video_post()
    aw.pop("images", None)
    assert _is_image_post(aw) is False


def test_image_post_keeps_aweme_type_out_of_the_verdict():
    """只认 aweme_type=68 会在平台改枚举值后重新误判，判据必须是"有没有视频流"。"""
    aw = _image_post()
    aw["aweme_type"] = 0            # 平台改了类型码
    assert _is_image_post(aw) is True


def test_image_post_is_stored_as_image_not_video():
    item = _aweme_to_item(_image_post())
    assert item["content_type"] == "image", "图文帖写成 video 会让全量去下背景音乐"


def test_image_post_has_no_download_url():
    """留一个空 download_url 是最关键的：worker 见直链就下，见空则不会下音频。"""
    item = _aweme_to_item(_image_post())
    assert item["extra"]["download_url"] == ""
    assert item["extra"]["download_urls"] == []


def test_image_post_uses_first_image_as_cover():
    item = _aweme_to_item(_image_post())
    assert item["cover_url"].endswith("img0.jpeg")


def test_video_post_still_carries_direct_download_url():
    item = _aweme_to_item(_video_post())
    assert item["content_type"] == "video"
    assert item["extra"]["download_url"], "真视频的直链不能因为这次修复被清空"
    assert item["extra"]["download_urls"]


def test_image_post_still_keeps_metrics_and_metadata():
    """标成图文不等于丢掉互动数据——素材库仍要显示赞/藏/分享。"""
    item = _aweme_to_item(_image_post())
    assert item["metrics"]["like"] == 355
    assert item["metrics"]["favorite"] == 286
    assert item["author_name"] == "JC的AI实验室"
    assert item["url"].endswith("/7691245712365324398")


@pytest.mark.parametrize("images", [[], [{"url_list": []}]])
def test_posts_without_usable_images_are_not_image_posts(images):
    """images 为空 / 没有 url 的帖子仍按视频处理（部分响应会留空数组）。"""
    aw = _image_post()
    aw["images"] = images
    if not images or not (images[0].get("url_list")):
        # 有视频流时不该判成图文
        assert _is_image_post(aw) is False


@pytest.mark.asyncio
async def test_douyin_search_uses_same_image_post_classification(monkeypatch):
    """关键词搜索结果也必须走同一套规整：图文帖不能硬编码成 video。"""
    from app.modules import douyin_browser_fetch
    from app.modules.crawler.client import search_douyin

    async def fake_fetch_json(*args, **kwargs):
        return {
            "data": [
                {"aweme_info": _image_post()},
                {"aweme_info": _video_post()},
            ],
            "has_more": 0,
        }

    monkeypatch.setattr(douyin_browser_fetch, "fetch_json", fake_fetch_json)
    items = await search_douyin("codex", "cookie", 10, "latest")
    assert [item["content_type"] for item in items] == ["image", "video"]
    assert items[0]["extra"]["download_url"] == ""
    assert items[1]["extra"]["download_url"]
