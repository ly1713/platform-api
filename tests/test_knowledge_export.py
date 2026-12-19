import json
from datetime import datetime

import pytest
from sqlalchemy import event

from app.models import (
    AnalysisResult,
    ContentItem,
    ContentMetricSnapshot,
    MediaAsset,
    Transcript,
    VideoUnderstanding,
    ViralBreakdown,
)
from app.services.knowledge_export import ExportError, generate, generate_batch
from app.services.queries import AssetBundle


def sample():
    return AssetBundle(
        asset=MediaAsset(
            id=4, content_id=7, relative_path="/private", transcribe_status="done"
        ),
        content=ContentItem(
            id=7,
            title="同名",
            platform="douyin",
            external_id="abcd",
            duration_sec=20,
            url="https://example.org/watch?token=private#private",
        ),
        transcript=Transcript(
            full_text="原句。第二句",
            segments=[
                {"start": 0.25, "end": 1, "text": "原句。"},
                {"start": 2, "end": 3, "text": "错配"},
                {"start": 2, "end": 30, "text": "第二句"},
                {"start": 2, "end": 4, "text": "第二句"},
            ],
        ),
        analysis=AnalysisResult(tags=["口播"], summary="摘要"),
        understanding=VideoUnderstanding(
            status="done",
            summary="画面",
            low_confidence=True,
            timeline=[{"t": 2, "event": "开箱"}],
            routing={"key": "private"},
        ),
        breakdown=ViralBreakdown(
            status="done",
            verdict="反差",
            sections={"hook": {"why": "对比", "api_key": "private"}},
            error="private",
        ),
    )


def test_content_and_digest():
    b = sample()
    d = generate(b)
    assert [b.transcript.full_text[a.char_start : a.char_end] for a in d.anchors] == [
        "原句。",
        "第二句",
    ]
    text = d.body.decode()
    for value in [
        "口播",
        "开箱",
        "对比",
        "低置信度",
        "[250,1000)",
        "[2000,4000)",
        "https://example.org/watch",
    ]:
        assert value in text
    for value in ["private", "错配", "30000", "[2000,3000)"]:
        assert value not in text
    assert generate(b).body == d.body
    assert d.manifest("demo", 1)["item"] == "asset4"
    for source, rev in [("../bad", 1), ("demo", 0), ("demo", True)]:
        with pytest.raises(ExportError):
            d.manifest(source, rev)
    b.content.title = "新标题"
    assert generate(b).body != d.body
    b.content.title = "同名"
    b.analysis.tags.append("新标签")
    assert generate(b).body != d.body


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("no_speech", "no_speech"),
        ("pending", "pending"),
        ("done", "unknown"),
        ("error", "error"),
    ],
)
def test_partial(status, expected):
    b = sample()
    b.asset.transcribe_status = status
    b.transcript = None
    b.breakdown.status = "doing"
    b.understanding.status = "error"
    body = generate(b).body.decode()
    assert json.loads(body)["transcript_state"] == expected
    assert not any(v in body for v in ["画面", "反差", "private"])


def test_long_text():
    b = sample()
    b.content.title = "长" * 510
    b.transcript.full_text = "a" * 7500 + "。" + "口播" * 43000 + "末尾"
    parts = json.loads(generate(b).body)["parts"]
    assert max(len(p["text"]) for p in parts) <= 11000
    raw = [p["text"] for p in parts if p["origin"] == "transcript"]
    assert raw[0].endswith("。")
    assert "".join(raw) == b.transcript.full_text
    b.transcript.full_text = "字" * (11000 * 256)
    with pytest.raises(ExportError):
        generate(b)
    b.asset.transcribe_status = "no_speech"
    with pytest.raises(ExportError):
        generate(b)


def test_batch(session):
    ids = []
    for n in range(3):
        c = ContentItem(
            account_id=1, platform="douyin", external_id=str(n), title="同名"
        )
        session.add(c)
        session.flush()
        a = MediaAsset(
            content_id=c.id,
            relative_path="private",
            deleted_at=datetime.now() if n == 2 else None,
        )
        session.add(a)
        session.flush()
        ids.append(a.id)
        session.add(ContentMetricSnapshot(content_id=c.id, play=100))
    session.flush()
    calls = []

    def count(*args):
        calls.append(1)

    event.listen(session.bind, "before_cursor_execute", count)
    try:
        docs = list(generate_batch(session, [ids[1], ids[0], *ids, 999]))
    finally:
        event.remove(session.bind, "before_cursor_execute", count)
    assert len(calls) == 6
    assert [d.asset_id for d in docs] == ids[1::-1]
    assert docs[0].metrics["play"] == 100
    cid = session.get(MediaAsset, ids[1]).content_id
    session.add(ContentMetricSnapshot(content_id=cid, play=200))
    session.flush()
    (changed,) = generate_batch(session, [ids[1]])
    assert changed.metrics["play"] == 200 and changed.body == docs[0].body
    session.add(Transcript(asset_id=ids[1], full_text="补充口播"))
    session.flush()
    (updated,) = generate_batch(session, [ids[1]])
    assert updated.body != changed.body
    session.get(MediaAsset, ids[1]).transcribe_status = "no_speech"
    session.flush()
    failed, good = generate_batch(session, ids[1::-1])
    assert failed.asset_id == ids[1] and "无人声" in failed.reason
    assert good.body == docs[1].body
    with pytest.raises(ExportError):
        list(generate_batch(session, [1] * 501))


def test_whitespace_boundary_and_unicode_offsets():
    b = sample()
    b.transcript.full_text = "🌍" + "一" * 10999 + "\n"
    b.transcript.segments = [{"start": 0, "end": 1.5, "text": "🌍一"}]
    d = generate(b)
    assert d.anchors[0].char_end == 2
    parts = json.loads(d.body)["parts"]
    assert (
        "".join(p["text"] for p in parts if p["origin"] == "transcript")
        == b.transcript.full_text
    )


@pytest.mark.parametrize(
    "url", ["file:///private", "https://user:private@example.com", "http://[private"]
)
def test_unsafe_source_link_is_not_exported(url):
    bundle = sample()
    bundle.content.url = url
    assert "private" not in generate(bundle).body.decode()


def test_limits_and_malformed_segments():
    bundle = sample()
    bundle.transcript.segments = [
        {"start": float("nan"), "end": 1, "text": "原句。"},
        {"start": -1, "end": 1, "text": "原句。"},
        {"start": True, "end": 2, "text": "原句。"},
        {"start": 2, "end": 2, "text": "原句。"},
        None,
    ]
    assert generate(bundle).anchors == ()
    bundle.transcript.full_text = "🌍" * 2_100_000
    with pytest.raises(ExportError, match="字节"):
        generate(bundle)


def test_snapshot_not_shared_between_items():
    with pytest.raises(ExportError, match="指标"):
        generate(sample(), ContentMetricSnapshot(content_id=9, play=1))


def test_nested_credentials_and_evidence():
    b = sample()
    b.content.title = "标题 https://host.test/a?token=NOT_PUBLIC"
    b.transcript.full_text = "口述 Authorization: Bearer NOT_PUBLIC 后续口述"
    b.understanding.dimensions = {
        "条目": [
            {
                "access_key": "NOT_PUBLIC",
                "accessKeyId": "NOT_PUBLIC",
                "参考": "https://host.test/x?signature=NOT_PUBLIC#NOT_PUBLIC",
                "备注": "sk-TESTONLY123456",
                "本机路径": "/private/NOT_PUBLIC",
                "凭证": "NOT_PUBLIC",
                "解释": "保留我",
            }
        ]
    }
    b.understanding.category_reason = "判断依据"
    b.understanding.category_confidence = 0.72
    b.understanding.signals = {"peak": 12}
    b.understanding.evidence_class = "reaction"
    b.breakdown.data_context = {"compare": "上下文", "password": "NOT_PUBLIC"}
    b.breakdown.contract_version = "fixture-v2"
    text = generate(b).body.decode()
    assert "NOT_PUBLIC" not in text and "TESTONLY" not in text
    for value in [
        "保留我",
        "后续口述",
        "判断依据",
        "0.72",
        "peak",
        "reaction",
        "上下文",
        "fixture-v2",
        "https://host.test/x",
    ]:
        assert value in text
    b.understanding.signals = {"peak": 15}
    assert generate(b).body.decode() != text


def test_local_paths_and_file_names_are_hidden():
    b = sample()
    b.understanding.dimensions = {
        "条目": [
            {
                "source_path": "NOT_PUBLIC/local-only.mp4",
                "video_file": "NOT_PUBLIC.mp4",
                "相对路径": "NOT_PUBLIC/private",
                "文件名": "NOT_PUBLIC.txt",
                "备注": (
                    "保留说明 C:\\Users\\NOT_PUBLIC\\secret.png "
                    "\\\\nas\\share\\NOT_PUBLIC.mp4 /home/NOT_PUBLIC/a.txt "
                    "公开地址 https://example.org/watch?token=NOT_PUBLIC"
                ),
            }
        ]
    }
    b.transcript.full_text = "原句。路径 /home/NOT_PUBLIC/voice.txt 结束"
    text = generate(b).body.decode()
    assert "NOT_PUBLIC" not in text
    assert "local-only" not in text
    for value in ["保留说明", "公开地址", "https://example.org/watch", "结束"]:
        assert value in text
