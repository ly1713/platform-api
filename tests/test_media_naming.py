"""媒体文件命名：长标题 / 多P / 长内容 ID 都不能互相覆盖。

验收场景对应用户真实数据：标题中文长（GBK 体量大）、B站多P、内容 ID 必须保留
在文件名末尾（续跑靠 ``endswith(id)`` 判断同一内容）。旧实现三处各写一套命名
和截断，叠加后要么超 255 字节落盘失败，要么把内容 ID/分P 截掉导致覆盖。
"""

from app.modules import media_naming


def _bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def test_long_title_keeps_part_and_cid_within_budget():
    title = "超长标题测试" * 80
    name = media_naming.build_media_filename(
        title,
        cid="BV1xx411c7mD",
        part="01",
        part_title="第一集：开场与介绍",
    )
    assert _bytes(name) <= media_naming.MAX_FILENAME_BYTES
    assert "_p01" in name
    assert name.endswith("_BV1xx411c7mD")
    assert "第一集" in name


def test_multipart_pages_with_same_long_title_do_not_collide():
    title = "同一个视频的超级长标题" * 60
    names = {
        media_naming.build_media_filename(
            title, cid="BV1xx411c7mD", part=f"{idx:02d}", part_title=f"第{idx}集"
        )
        for idx in range(1, 5)
    }
    assert len(names) == 4
    assert all(_bytes(name) <= media_naming.MAX_FILENAME_BYTES for name in names)
    assert all(name.endswith("_BV1xx411c7mD") for name in names)


def test_different_cids_do_not_collide_even_with_identical_long_title():
    title = "完全相同的超长标题" * 60
    a = media_naming.build_media_filename(title, cid="BV1aaaaaaaaa", part="01")
    b = media_naming.build_media_filename(title, cid="BV1bbbbbbbbb", part="01")
    assert a != b
    assert a.endswith("_BV1aaaaaaaaa")
    assert b.endswith("_BV1bbbbbbbbb")
    assert _bytes(a) <= media_naming.MAX_FILENAME_BYTES
    assert _bytes(b) <= media_naming.MAX_FILENAME_BYTES


def test_extension_is_preserved_and_counted_in_budget():
    name = media_naming.build_media_filename(
        "长标题" * 60, cid="12345", ext="mp4"
    )
    assert name.endswith(".mp4")
    assert "12345" in name
    assert _bytes(name) <= media_naming.MAX_FILENAME_BYTES


def test_absent_title_falls_back_to_cid_then_video():
    assert media_naming.build_media_filename("", cid="BV123") == "BV123"
    assert media_naming.build_media_filename("", cid="") == "video"


def test_sanitize_component_cleans_without_truncating():
    cleaned = media_naming.sanitize_component('a/b:c*d?e"f<g>h|i  j')
    assert cleaned == "a_b_c_d_e_f_g_h_i_j"
    assert media_naming.sanitize_component("   ") == ""
    assert media_naming.sanitize_component("   ", fallback="video") == "video"
    long_value = "长" * 200
    assert media_naming.sanitize_component(long_value) == long_value


def test_truncate_bytes_never_splits_multibyte_characters():
    text = "中文" * 100
    out = media_naming.truncate_bytes(text, 10)
    assert _bytes(out) <= 10
    assert "�" not in out


def test_strip_extension():
    assert media_naming.strip_extension("abc.mp4") == "abc"
    assert media_naming.strip_extension("abc") == "abc"
    assert media_naming.strip_extension(".hidden") == ".hidden"
