"""博主蒸馏三份契约的硬规则单测（纯函数，无 DB/IO）。"""

from app.core.article_distill_contract import (
    ARTICLE_GLOBAL_SECTION_SPEC,
    ARTICLE_PILLAR_SECTION_SPEC,
    build_global_prompt,
    build_pillar_prompt,
    build_repair_prompt,
    collect_card_quotes,
    render_quote_bank,
    validate_article_card,
    validate_article_playbook,
)
from app.core.video_craft_contract import (
    VIDEO_CRAFT_CONTRACT_VERSION,
    validate_craft,
)
from app.core.video_distill_contract import (
    VIDEO_GLOBAL_SECTION_SPEC,
    VIDEO_PILLAR_SECTION_SPEC,
    validate_video_card,
    validate_video_playbook,
)


def _codes(issues, level=None):
    return [i["code"] for i in issues if level is None or i.get("level") == level]


def _hard(issues):
    return _codes(issues, "hard")


# ------------------------------------------------------------------ craft


def _craft_measurements():
    return {
        "duration_sec": 30.0,
        "shots": [
            {"shot_id": "s1", "start": 0.0, "end": 10.0, "duration": 10.0},
            {"shot_id": "s2", "start": 10.0, "end": 30.0, "duration": 20.0},
        ],
    }


def _craft_raw():
    return {
        "shots": [
            {"shot_id": "s1", "shot_size": "中景", "camera_angle": "平视", "camera_move": "固定"},
            {"shot_id": "s2", "shot_size": "特写", "camera_angle": "仰拍", "camera_move": "推"},
        ],
        "transitions": [
            {"from_shot_id": "s1", "to_shot_id": "s2", "time": 10.0, "type": "硬切"},
        ],
        "editing": {"techniques": [{"type": "跳切", "shot_ids": ["s1"], "time": 5.0}]},
        "sound": {"model_hears_audio": True},
        "subtitles": {"present": True, "position": "底部"},
        "highlights": [
            {"role": "钩子", "start": 0.0, "end": 5.0, "quote": "大家好", "why": "开场"},
        ],
        "confidence": 0.8,
        "uncertainties": [],
    }


def test_validate_craft_accepts_minimal_valid_output():
    norm, issues = validate_craft(_craft_raw(), _craft_measurements(), "大家好，今天讲三个技巧")
    assert norm["contract_version"] == VIDEO_CRAFT_CONTRACT_VERSION
    assert [s["shot_id"] for s in norm["shots"]] == ["s1", "s2"]
    assert not _hard(issues)


def test_validate_craft_flags_missing_extra_out_of_order_shots():
    measurements = _craft_measurements()

    raw = _craft_raw()
    raw["shots"] = [raw["shots"][0]]
    _, issues = validate_craft(raw, measurements, "x")
    assert "missing_shots" in _hard(issues)

    raw = _craft_raw()
    raw["shots"].append({"shot_id": "s9", "shot_size": "中景"})
    _, issues = validate_craft(raw, measurements, "x")
    assert "unknown_shot_id" in _hard(issues)

    raw = _craft_raw()
    raw["shots"] = list(reversed(raw["shots"]))
    _, issues = validate_craft(raw, measurements, "x")
    assert "shot_order_mismatch" in _hard(issues)

    raw = _craft_raw()
    raw["shots"].append(dict(raw["shots"][0]))
    _, issues = validate_craft(raw, measurements, "x")
    assert "duplicate_shot_id" in _hard(issues)


def test_validate_craft_clamps_out_of_range_times():
    raw = _craft_raw()
    raw["highlights"] = [{"role": "钩子", "start": 0.0, "end": 99.0, "quote": "", "why": ""}]
    norm, issues = validate_craft(raw, _craft_measurements(), "")
    assert norm["highlights"][0]["end"] == 30.0
    assert "highlight_time" in _codes(issues)


def test_validate_craft_rejects_non_adjacent_transition():
    raw = _craft_raw()
    raw["transitions"] = [{"from_shot_id": "s2", "to_shot_id": "s1", "time": 10.0, "type": "硬切"}]
    _, issues = validate_craft(raw, _craft_measurements(), "x")
    assert "transition_not_adjacent" in _hard(issues)


def test_validate_craft_rejects_non_verbatim_quote():
    raw = _craft_raw()
    raw["highlights"] = [{"role": "钩子", "start": 0.0, "end": 5.0, "quote": "这句话原文没有", "why": ""}]
    _, issues = validate_craft(raw, _craft_measurements(), "大家好，今天讲三个技巧")
    assert "quote_not_verbatim" in _hard(issues)


def test_validate_craft_normalizes_unknown_enum():
    raw = _craft_raw()
    raw["shots"][0]["shot_size"] = "超远距"
    norm, issues = validate_craft(raw, _craft_measurements(), "x")
    assert norm["shots"][0]["shot_size"] == "其他"
    assert "enum_normalized" in _codes(issues, "soft")


# ------------------------------------------------------------------ video card / playbook


def _video_work_ctx():
    return {
        "duration_sec": 30.0,
        "transcript_text": "大家好，今天讲三个技巧",
        "shot_ids": ["s1", "s2"],
    }


def test_validate_video_card_rejects_non_verbatim_hook_quote():
    card = {
        "topic": "三个技巧",
        "hook": {"type": "提问", "start_sec": 0, "end_sec": 5, "quote": "原文没有这句", "why": "钩子"},
    }
    norm, issues = validate_video_card(card, _video_work_ctx())
    assert norm["topic"] == "三个技巧"
    assert "quote_not_verbatim" in _hard(issues)


def _video_ctx():
    return {
        "works": {
            1: {
                "duration_sec": 30.0,
                "transcript_text": "大家好，今天讲三个技巧",
                "shot_ids": ["s1", "s2"],
            }
        },
        "stat_ids": ["video.avg_shot_length_sec"],
        "pillar_ids": ["p1"],
    }


def _v_ev(quote="大家好"):
    return {"work_id": 1, "shot_ids": ["s1"], "times": [1.5], "quote": quote}


def _v_section():
    return {
        "summary": "概述",
        "items": [
            {
                "title": "要点",
                "detail": "细节",
                "when_to_use": "",
                "stat_refs": ["video.avg_shot_length_sec"],
                "evidence": [_v_ev()],
                "insufficient_evidence": False,
            }
        ],
        "evidence": [_v_ev()],
        "insufficient_evidence": False,
    }


def _v_pillar():
    return {
        "pillar_id": "p1",
        "name": "栏目一",
        "summary": "总结",
        "sections": {key: _v_section() for key, _label, _c in VIDEO_PILLAR_SECTION_SPEC},
        "when_to_use": ["场景"],
        "answers": [
            {"perspective": "受众", "question": "问", "answer": "答", "evidence": [_v_ev()]}
        ],
        "insufficient_evidence": False,
    }


def _v_playbook():
    return {
        "overview": {
            "positioning": "定位",
            "audience": "受众",
            "promise": "承诺",
            "platform_fit": "适配",
            "evidence": [_v_ev()],
            "insufficient_evidence": False,
        },
        "pillars": [_v_pillar()],
        "global_playbook": {key: _v_section() for key, _label, _c in VIDEO_GLOBAL_SECTION_SPEC},
        "evidence_index": [_v_ev()],
        "confidence": 0.7,
        "uncertainties": [],
    }


def test_validate_video_playbook_accepts_valid_document():
    norm, issues = validate_video_playbook(_v_playbook(), _video_ctx())
    assert not _hard(issues), issues
    assert len(norm["pillars"]) == 1
    assert set(norm["global_playbook"].keys()) == {k for k, _l, _c in VIDEO_GLOBAL_SECTION_SPEC}


def test_validate_video_playbook_flags_missing_pillars_and_unknown_work():
    playbook = _v_playbook()
    playbook["pillars"] = []
    _, issues = validate_video_playbook(playbook, _video_ctx())
    assert "missing_pillars" in _hard(issues)
    assert "missing_pillar" in _hard(issues)

    playbook = _v_playbook()
    playbook["global_playbook"]["shot_language"]["evidence"] = [
        {"work_id": 999, "shot_ids": ["s1"], "times": [], "quote": ""}
    ]
    playbook["global_playbook"]["shot_language"]["items"] = []
    _, issues = validate_video_playbook(playbook, _video_ctx())
    assert "unknown_work_id" in _hard(issues)


def test_validate_video_playbook_requires_evidence_or_insufficient_flag():
    playbook = _v_playbook()
    playbook["global_playbook"]["editing_rules"] = {
        "summary": "剪辑规则",
        "items": [],
        "evidence": [],
        "insufficient_evidence": False,
    }
    _, issues = validate_video_playbook(playbook, _video_ctx())
    assert "section_without_evidence" in _hard(issues)

    # 标了 insufficient_evidence 就允许零证据
    playbook = _v_playbook()
    playbook["global_playbook"]["editing_rules"] = {
        "summary": "剪辑规则",
        "items": [],
        "evidence": [],
        "insufficient_evidence": True,
    }
    _, issues = validate_video_playbook(playbook, _video_ctx())
    assert "section_without_evidence" not in _hard(issues)


# ------------------------------------------------------------------ article card / playbook

_ARTICLE_TEXT = "大家好，今天分享三个写作技巧。第一，先列大纲。第二，写好标题。第三，反复修改。"


def test_validate_article_card_backfills_quote_offsets():
    card = {
        "topic": "写作技巧",
        "opening_hook": {"type": "直接", "quote": "今天分享三个写作技巧", "why": "开场点题"},
    }
    norm, issues = validate_article_card(card, _ARTICLE_TEXT)
    hook = norm["opening_hook"]
    assert hook["quote"] == "今天分享三个写作技巧"
    assert _ARTICLE_TEXT[hook["char_start"] : hook["char_end"]] == hook["quote"]
    assert "quote_span_backfilled" in _codes(issues, "soft")


def test_validate_article_card_rejects_non_verbatim_quote():
    card = {
        "topic": "写作技巧",
        "opening_hook": {"type": "直接", "quote": "正文里根本没有这句", "why": ""},
    }
    _, issues = validate_article_card(card, _ARTICLE_TEXT)
    assert "quote_not_verbatim" in _hard(issues)


def _article_ctx():
    return {
        "works": {1: {"text": _ARTICLE_TEXT}},
        "stat_ids": ["article.chars"],
        "pillar_ids": ["p1"],
    }


def _a_ev(quote="今天分享三个写作技巧"):
    return {"work_id": 1, "quote": quote}


def _a_section():
    return {
        "summary": "概述",
        "items": [
            {
                "title": "要点",
                "detail": "细节",
                "when_to_use": "",
                "stat_refs": ["article.chars"],
                "evidence": [_a_ev()],
                "insufficient_evidence": False,
            }
        ],
        "evidence": [_a_ev()],
        "insufficient_evidence": False,
    }


def _a_pillar():
    return {
        "pillar_id": "p1",
        "name": "栏目一",
        "summary": "总结",
        "sections": {key: _a_section() for key, _label, _c in ARTICLE_PILLAR_SECTION_SPEC},
        "when_to_use": ["场景"],
        "answers": [
            {"perspective": "读者", "question": "问", "answer": "答", "evidence": [_a_ev()]}
        ],
        "insufficient_evidence": False,
    }


def _a_playbook():
    playbook = {
        "overview": {
            "positioning": "定位",
            "reader_persona": "读者画像",
            "promise": "承诺",
            "evidence": [_a_ev()],
            "insufficient_evidence": False,
        },
        "pillars": [_a_pillar()],
        "language_fingerprint": {
            "tone": "亲切",
            "person": "第一人称",
            "sentence_habit": "短句",
            "rhetoric": "少修辞",
            "catchphrases": [{"text": "大家好", "work_id": 1}],
            "evidence": [_a_ev("大家好")],
            "insufficient_evidence": False,
        },
        "quote_library": [{"text": "先列大纲", "work_id": 1, "why": "可复用"}],
        "evidence_index": [_a_ev()],
        "confidence": 0.75,
        "uncertainties": [],
    }
    for key, _label, _c in ARTICLE_GLOBAL_SECTION_SPEC:
        playbook[key] = _a_section()
    return playbook


def test_validate_article_playbook_accepts_valid_document():
    norm, issues = validate_article_playbook(_a_playbook(), _article_ctx())
    assert not _hard(issues), issues
    assert norm["language_fingerprint"]["tone"] == "亲切"
    ql = norm["quote_library"]
    assert ql and ql[0]["text"] == "先列大纲"
    assert _ARTICLE_TEXT[ql[0]["char_start"] : ql[0]["char_end"]] == "先列大纲"
    assert set(ARTICLE_GLOBAL_SECTION_SPEC[i][0] for i in range(len(ARTICLE_GLOBAL_SECTION_SPEC))) <= set(norm.keys())


def test_validate_article_playbook_flags_unknown_work_and_stat_ref():
    playbook = _a_playbook()
    playbook["title_library"] = {
        "summary": "标题库",
        "items": [
            {
                "title": "t",
                "detail": "d",
                "stat_refs": ["article.unknown_stat"],
                "evidence": [{"work_id": 999, "quote": "x"}],
                "insufficient_evidence": False,
            }
        ],
        "evidence": [],
        "insufficient_evidence": False,
    }
    _, issues = validate_article_playbook(playbook, _article_ctx())
    hard = _hard(issues)
    assert "unknown_stat_ref" in hard
    assert "unknown_work_id" in hard


def test_validate_article_playbook_requires_pillars():
    playbook = _a_playbook()
    playbook["pillars"] = []
    _, issues = validate_article_playbook(playbook, _article_ctx())
    assert "missing_pillars" in _hard(issues)


def _quote_bank_cards():
    return [
        {
            "work_id": 7,
            "title": "标题不进正文",
            "card": {
                "hook": {"text": "第一句引语", "char_start": 0, "char_end": 5},
                "sections": {
                    "x": {
                        "items": [
                            {"quote": "第一句引语", "char_start": 0, "char_end": 5},
                            {"quote": "第二句引语", "char_start": 6, "char_end": 11},
                        ]
                    }
                },
            },
        },
        {
            "content_id": 8,
            "card": {"sections": {"y": {"items": [{"text": "另一篇引语", "char_start": 2, "char_end": 7}]}}},
        },
    ]


def test_collect_card_quotes_dedupes_and_supports_content_id():
    quotes = collect_card_quotes(_quote_bank_cards())
    assert quotes == [
        {"work_id": 7, "quote": "第一句引语", "char_start": 0, "char_end": 5},
        {"work_id": 7, "quote": "第二句引语", "char_start": 6, "char_end": 11},
        {"work_id": 8, "quote": "另一篇引语", "char_start": 2, "char_end": 7},
    ]
    # 没有区间或缺字符区间的不收
    assert collect_card_quotes([{"work_id": 1, "card": {"q": {"quote": "无区间"}}}]) == []
    assert collect_card_quotes([]) == []


def test_render_quote_bank_empty_and_content():
    assert "（无）" in render_quote_bank([])
    bank = render_quote_bank(_quote_bank_cards())
    assert "证据引语库" in bank
    assert "第一句引语" in bank and "另一篇引语" in bank
    assert '"char_start": 0' in bank


def test_article_prompts_embed_quote_bank_and_copy_rule():
    cards = _quote_bank_cards()
    pillar_prompt = build_pillar_prompt(
        {"id": "p1", "name": "栏目", "summary": "摘要"}, cards, stats=[], questions=[]
    )
    assert "证据引语库" in pillar_prompt
    assert "原样复制" in pillar_prompt
    assert "第一句引语" in pillar_prompt
    assert "禁止把 article.xxx" in pillar_prompt

    global_prompt = build_global_prompt(cards=cards, pillars=[], stats=[], questions=[])
    assert "证据引语库" in global_prompt
    assert "原样复制" in global_prompt
    assert "第二句引语" in global_prompt
    assert "禁止把 article.xxx" in global_prompt

    no_cards = build_repair_prompt({"a": 1}, [{"level": "hard", "code": "x"}], scope="global")
    assert "证据引语库" not in no_cards
    with_cards = build_repair_prompt(
        {"a": 1}, [{"level": "hard", "code": "x"}], scope="global", cards=cards
    )
    assert "证据引语库" in with_cards
    assert "原样复制" in with_cards
    assert "另一篇引语" in with_cards


def test_video_prompts_forbid_raw_stat_ids_in_prose():
    from app.core import video_distill_contract as vc

    cards = [{"work_id": 1, "title": "视频"}]
    pillar_prompt = vc.build_pillar_prompt(
        {"id": "p1", "name": "栏目", "summary": "摘要"}, cards, stats=[], questions=[]
    )
    global_prompt = vc.build_global_prompt(cards=cards, pillars=[], stats=[], questions=[])
    for prompt in (pillar_prompt, global_prompt):
        assert "禁止把 video.xxx" in prompt
        assert "原样写进正文" in prompt
