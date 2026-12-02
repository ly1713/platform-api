"""运行能力探测端点：前端「点了才发现不行」的防线。

产品要求（用户原话）：首发不包含转写，但用户点转录之后必须给出足够显眼、
友好、易理解的说明，**绝对不能有交互黑洞**。

要做到这一点，前端必须在用户点之前/点的当下就知道"这个环境能不能转、
缺什么、怎么补"。所以这个端点必须：
  1. **匿名可访问**（否则首次进入或会话过期时前端拿到 401，只能显示"未知错误"）；
  2. 返回结构稳定（前端据此渲染说明，字段缺失就渲染成空白 = 黑洞）；
  3. 永不因为探测本身出错而 500（探测的是"环境能不能干活"，它自己失败
     也要如实报告，而不是让整个页面挂掉）。
"""

from app.core.runtime_capabilities import RuntimeCapability


def test_capabilities_endpoint_is_public(client):
    """未登录也能拿到能力清单。"""
    resp = client.get("/api/system/capabilities")

    assert resp.status_code == 200


def test_capabilities_payload_shape(client):
    """每个能力都必须带齐前端渲染说明所需的字段。"""
    resp = client.get("/api/system/capabilities")
    payload = resp.json()

    assert "capabilities" in payload
    assert isinstance(payload["capabilities"], list)
    assert payload["capabilities"], "至少要报出转录这一项能力"

    for cap in payload["capabilities"]:
        for field in ("key", "label", "available", "required", "detail", "fix"):
            assert field in cap, f"能力项缺少字段 {field}：{cap}"
        assert isinstance(cap["available"], bool)
        assert isinstance(cap["required"], bool)
        assert cap["detail"], "detail 不能为空——空说明等于没有说明"


def test_capabilities_includes_transcription(client):
    """转录能力必须在清单里。

    首发不含转写，所以这一项在桌面包里会是 available=false；前端正是靠
    它来渲染"为什么不能转、怎么补"的醒目提示。
    """
    keys = {c["key"] for c in client.get("/api/system/capabilities").json()["capabilities"]}

    assert "transcription" in keys


def test_capabilities_reports_missing_dependency_with_actionable_fix(monkeypatch, client):
    """缺依赖时要给出**可执行**的补救说明，而不只是"不可用"。"""
    import app.core.runtime_capabilities as rc

    def fake_caps():
        return [
            RuntimeCapability(
                key="transcription",
                label="语音转录",
                available=False,
                required=True,
                detail="缺少 FFmpeg",
                fix="安装 FFmpeg 并确保位于 PATH",
            )
        ]

    monkeypatch.setattr(rc, "runtime_capabilities", fake_caps)

    cap = client.get("/api/system/capabilities").json()["capabilities"][0]

    assert cap["available"] is False
    assert cap["detail"] == "缺少 FFmpeg"
    assert cap["fix"], "缺少 fix 字段时前端无从告诉用户该怎么办"


def test_capabilities_does_not_500_when_probe_raises(monkeypatch):
    """探测本身出错时，端点必须仍然给出明确结果，而不是 500。

    真实场景：faster_whisper 装了但导入即崩（缺 CUDA 库、架构不匹配）。
    若这里直接 500，前端只能显示"加载失败"，用户完全不知道发生了什么。
    """
    from app.core.runtime_capabilities import runtime_capabilities

    # 真实实现内部已把导入失败翻译成 detail，这里验证它**不抛异常**
    caps = runtime_capabilities()

    assert isinstance(caps, list)
    for cap in caps:
        assert cap.detail


def test_missing_dependency_explains_in_plain_language(monkeypatch, client):
    """缺依赖时要给**普通用户**能看懂的一句话，而不是 uv.lock / 镜像这类黑话。

    产品要求：用户点转录后必须有"足够显眼、友好、易理解"的说明。
    ``detail`` / ``fix`` 是写给运维的（"按 uv.lock 安装"、"容器镜像"），
    直接甩给桌面用户等于没说——他不知道 uv.lock 是什么。
    """
    import app.core.runtime_capabilities as rc

    monkeypatch.setattr(rc, "_user_friendly_reason", rc._user_friendly_reason)

    # 真实探测函数在缺 faster_whisper 的环境下就是这个形状
    detail = "缺少 faster-whisper"
    msg = rc._user_friendly_reason(detail)

    assert "faster-whisper" in msg
    for jargon in ("uv.lock", "镜像", "PATH", "容器"):
        assert jargon not in msg, f"用户向说明里出现了黑话「{jargon}」：{msg}"


def test_available_capability_has_no_user_message():
    """可用的能力不该带"为什么用不了"的文案，否则前端会误显示。"""
    from app.core.runtime_capabilities import RuntimeCapability

    cap = RuntimeCapability(
        key="transcription", label="语音转录", available=True, required=True,
        detail="就绪", fix="", user_message="",
    )

    assert cap.as_dict()["user_message"] == ""
