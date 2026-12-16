"""正式包静态托管：缓存头必须正确，否则升级后用户看到旧界面。

回归背景：/assets 与 index.html 都只带 ETag、没有 Cache-Control，浏览器按启发式
把 index.html 缓存住，升级后仍加载旧的 hashed bundle——用户在新版本里看到旧 UI
（实测踩到：升级到新版后前端仍显示"手填版本号"的旧升级交互）。
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import mount_frontend


def _client(tmp_path):
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "brand").mkdir(parents=True)
    (static / "index.html").write_text(
        '<!doctype html><script src="/assets/index-ABC123.js"></script>', encoding="utf-8"
    )
    (static / "assets" / "index-ABC123.js").write_text("console.log(1)", encoding="utf-8")
    # public/ 下的原样文件（品牌图、favicon、webmanifest）不走 /assets 的 hash 目录，
    # 只能靠 SPA 回退里的「确实是文件就原样返回」那一步命中。
    (static / "brand" / "mark.png").write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    (static / "site.webmanifest").write_text('{"name":"x"}', encoding="utf-8")
    app = FastAPI()
    mount_frontend(app, static)
    return TestClient(app)


def test_index_html_is_no_cache(tmp_path):
    """index.html 必须 no-cache：升级后要能拿到引用新 bundle 的新 index。"""
    with _client(tmp_path) as c:
        r = c.get("/")
        assert r.status_code == 200
        assert "no-cache" in r.headers.get("cache-control", "")


def test_hashed_asset_is_immutable(tmp_path):
    """带 hash 的 /assets 资源可长缓存 immutable。"""
    with _client(tmp_path) as c:
        r = c.get("/assets/index-ABC123.js")
        assert r.status_code == 200
        cc = r.headers.get("cache-control", "")
        assert "immutable" in cc and "max-age=31536000" in cc


def test_spa_fallback_is_no_cache(tmp_path):
    """深链回退也回 index.html，同样 no-cache。"""
    with _client(tmp_path) as c:
        r = c.get("/settings/deep/link")
        assert r.status_code == 200
        assert "no-cache" in r.headers.get("cache-control", "")


def test_missing_static_dir_raises(tmp_path):
    """开启托管但产物不存在时明确报错，而不是静默返回空白。"""
    import pytest

    with pytest.raises(RuntimeError):
        mount_frontend(FastAPI(), tmp_path / "nope")


def test_public_file_is_served_verbatim(tmp_path):
    """public/ 里的原样文件必须原样返回，不能被 SPA 回退换成 index.html。

    回归背景：`_spa_fallback(request, full_path="")` 依赖 Starlette 把路径参数
    当关键字实参传进来，但 Starlette 1.x 的 `request_response` 只传 `request`，
    于是 `full_path` 恒为空串、`candidate` 恒等于 static 根目录（不是文件），
    结果 /brand/*、favicon、site.webmanifest 全部返回 200 + index.html。
    状态码是 200，页面也不报错，所以肉眼和「无报错」断言都抓不到——只有
    检查 content-type 与字节内容才看得出来。
    """
    with _client(tmp_path) as c:
        png = c.get("/brand/mark.png")
        assert png.status_code == 200
        assert png.headers["content-type"] == "image/png"
        assert png.content == b"\x89PNG\r\n\x1a\nfakepng"

        manifest = c.get("/site.webmanifest")
        assert manifest.status_code == 200
        assert manifest.content == b'{"name":"x"}'

        # 原样文件同样要 no-cache：升级后品牌图可能被替换，长缓存会让用户看到旧的。
        assert "no-cache" in png.headers.get("cache-control", "")


def test_unknown_api_path_returns_json_404(tmp_path):
    """不存在的 /api/* 必须回 JSON 404，不能落进 index.html（200 text/html）。"""
    with _client(tmp_path) as c:
        for path in ("/api/does-not-exist", "/api", "/api/system/health"):
            r = c.get(path)
            assert r.status_code == 404, path
            assert r.headers["content-type"].startswith("application/json"), path
            assert r.json() == {"detail": "Not Found"}


def test_unknown_path_still_falls_back_to_index(tmp_path):
    """不存在的路径仍然回 index.html（SPA 深链要靠它），不能变成 404。"""
    with _client(tmp_path) as c:
        r = c.get("/no/such/file.png")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert b"index-ABC123.js" in r.content
