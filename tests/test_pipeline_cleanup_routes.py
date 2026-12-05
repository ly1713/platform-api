"""路由检查：新端点必须在生成前端的操作表里，否则前端调不到。

这个检查不是形式主义——`web/src/api.generated.ts` 由后端 OpenAPI 生成，前端
`apiCall('...')` 用的就是生成出来的操作 ID。端点漏进生成结果，前端只能手写
URL，类型与鉴权就会慢慢漂开。

注意：这里**只读已注册的路由表**，不 reload `app.main`。早先的写法在同一个
pytest 进程里 reload 了 `app.db`/`app.main`，导致后续所有测试拿到的是一个被
换掉的 engine，整批报 "no such table"——测试之间必须互不影响。
"""

from app.api import pipeline


def _paths() -> dict:
    from app.main import app

    return app.openapi()["paths"]


def test_queue_cleanup_endpoints_are_in_the_openapi_schema():
    paths = _paths()

    assert "/api/pipeline/jobs/failed/preview" in paths
    assert "get" in paths["/api/pipeline/jobs/failed/preview"]

    assert "/api/pipeline/jobs/failed/cleanup" in paths
    assert "post" in paths["/api/pipeline/jobs/failed/cleanup"]


def _first_match(path: str, method: str) -> str:
    """在真实路由表里跑一遍匹配，返回**第一条命中**的路由模板。

    FastAPI 按注册顺序匹配，第一条命中的胜出。所以「会不会被别的路由抢走」
    这个问题只能靠匹配器回答，靠读代码里的注册顺序回答不了——`/jobs/failed/
    preview` 是两段路径，天然不撞单段的 `/jobs/{job_id}`，但将来有人加一条
    `/jobs/{job_id}/{action}` 就会真的撞上。
    """
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    for route in pipeline.router.routes:
        match, _ = route.matches(scope)
        if match.name == "FULL":
            return route.path
    return ""


def test_cleanup_routes_are_not_shadowed_by_parameterised_routes():
    """`/jobs/failed/...` 不能被当成 `job_id="failed"` 解析掉。

    被抢走的话前端拿到的是 422（参数解析失败），而不是真正的清除结果——
    这种错在界面上表现为「点了没反应」，最难查。
    """
    assert _first_match("/api/pipeline/jobs/failed/preview", "GET") == "/api/pipeline/jobs/failed/preview"
    assert _first_match("/api/pipeline/jobs/failed/cleanup", "POST") == "/api/pipeline/jobs/failed/cleanup"


def test_cleanup_endpoint_takes_an_optional_job_type_filter():
    """按类型清（只清视频理解）必须能选，不能只能一把清光。"""
    paths = _paths()
    params = paths["/api/pipeline/jobs/failed/cleanup"]["post"].get("parameters") or []
    names = {p["name"] for p in params}

    assert "job_type" in names
    job_type = next(p for p in params if p["name"] == "job_type")
    assert job_type.get("required") is False, "不传就是不限类型，这个参数必须可选"
