"""재발 버그 회귀 테스트.

여기 있는 테스트는 전부 **실제로 한 번 이상 터졌던 사고**를 그대로 못 박은 것이다.
(설교 자막·선정 파이프라인은 순수 함수가 많은데 테스트가 하나도 없어서, 같은 버그가
얼굴만 바꿔 반복됐다: "끝이 뚝 끊긴다" 3가지 다른 원인, 자막 위치 부호 반전,
1줄 폭 분절 실패, 무음 제거 후 자막 밀림 등.)

새 버그를 고칠 때는 여기에 그 상황을 재현하는 테스트를 먼저 추가할 것.

    venv\\Scripts\\python.exe -m pytest tests -q
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from src.captions import (
    CaptionLine,
    _clamp_lines_non_overlap,
    _remap_after_silence_removal,
    _y_position,
    chunk_words_into_lines,
    shift_ass_times,
)
from src.highlights import Clip, load_clips_json, save_clips_json
from src.models import ALLOWED_MODELS, ANALYSIS_MODEL, EXECUTION_MODEL, sanitize
from src.render import _combine_keep, _intersect_intervals
from src.scoring import compute_scores
from src.sermon_cut import (
    Sentence,
    _is_incomplete,
    _starts_with_structure_marker,
    build_sentences,
    dedupe_cuts,
    merge_adjacent_cuts,
    trim_lead_words,
    verify_and_fix,
)
from src.transcribe import Segment, Transcript, Word


def W(a: float, b: float, t: str) -> Word:
    return Word(start=a, end=b, text=t)


def S(idx: int, a: float, b: float, t: str) -> Sentence:
    return Sentence(idx=idx, start=a, end=b, text=t)


# ───────────────────────── 문장 재조립 (선정 v2 1단계) ─────────────────────────

def test_build_sentences_splits_on_punctuation():
    """마침표/물음표에서 문장이 갈려야 한다. 여기가 어긋나면 v2의 모든 문장 번호가 밀린다."""
    tr = Transcript(language="ko", duration_sec=10.0, segments=[
        Segment(start=0.0, end=6.0, text="", words=[
            W(0.0, 0.5, "하나님은"), W(0.5, 1.0, "사랑이십니다."),
            W(1.2, 1.7, "여러분"), W(1.7, 2.3, "믿으십니까?"),
            W(2.5, 3.0, "저는"), W(3.0, 3.6, "믿습니다."),
        ]),
    ])
    sents = build_sentences(tr)
    assert [s.text for s in sents] == [
        "하나님은 사랑이십니다.", "여러분 믿으십니까?", "저는 믿습니다.",
    ]
    assert sents[0].start == 0.0 and sents[0].end == 1.0
    assert [s.idx for s in sents] == [0, 1, 2]


def test_build_sentences_splits_on_long_pause():
    """마침표가 없어도 1.2초 이상 침묵이면 문장을 나눈다(자동자막에 구두점이 빠지는 경우)."""
    tr = Transcript(language="ko", duration_sec=10.0, segments=[
        Segment(start=0.0, end=8.0, text="", words=[
            W(0.0, 0.4, "그래서"), W(0.4, 0.9, "제가"), W(0.9, 1.4, "말씀드립니다"),
            W(4.0, 4.4, "여러분"), W(4.4, 5.0, "감사합시다"),
        ]),
    ])
    sents = build_sentences(tr)
    assert len(sents) == 2
    assert sents[1].text.startswith("여러분")


# ───────── "끝이 뚝 끊긴다" 재발 방지: 미완 문장 판정 + 끝 확장 ─────────

@pytest.mark.parametrize("text", [
    "그래서 우리가 기도할 때,",          # 쉼표로 끝남
    "여러분 이거 아십니까?",             # 질문 → 답이 다음 문장
    "하나님이 우리를 사랑하시는데",       # 접속형 어미(-는데)
])
def test_is_incomplete_detects_dangling_end(text):
    assert _is_incomplete(text) is True


@pytest.mark.parametrize("text", [
    "하나님은 우리를 사랑하십니다.",
    "그것이 복입니다.",
])
def test_is_incomplete_accepts_complete_sentence(text):
    assert _is_incomplete(text) is False


def test_verify_and_fix_extends_past_incomplete_ending():
    """끝 문장이 미완이면 착지까지 확장해야 한다 — '이름을 그래서'처럼 말 중간에
    끊긴 실측 사고의 재발 방지."""
    sents = [
        S(0, 0.0, 5.0, "오늘 본문을 보겠습니다."),
        S(1, 5.0, 12.0, "하나님이 우리를 부르신 이유는 분명합니다."),
        S(2, 12.0, 20.0, "그것은 우리가 복의 통로가 되게 하시려고,"),   # 미완(쉼표+-려고)
        S(3, 20.0, 28.0, "우리를 통해 이웃을 살리시려는 것입니다."),
    ]
    cut, log = verify_and_fix({"core": 1, "start": 0, "end": 2}, sents, 15.0, 60.0, 90.0)
    assert cut is not None
    assert cut["end"] == 3, f"미완 끝이 확장되지 않았다: {log}"


def test_verify_and_fix_keeps_core_sentence_inside():
    """핵심 문장(core)이 구간 밖이면 구간을 넓혀 반드시 포함해야 한다."""
    sents = [S(i, i * 6.0, i * 6.0 + 6.0, f"문장{i}입니다.") for i in range(8)]
    cut, _ = verify_and_fix({"core": 5, "start": 0, "end": 2}, sents, 10.0, 60.0, 90.0)
    assert cut is not None
    assert cut["start"] <= 5 <= cut["end"]


def test_verify_and_fix_strips_structure_marker_start():
    """'둘째,' 같은 구조 표지로 시작하면 떼어낸다(훅이 죽으므로)."""
    assert _starts_with_structure_marker("둘째, 기도해야 합니다.")
    sents = [
        S(0, 0.0, 4.0, "둘째, 우리는 기도해야 합니다."),
        S(1, 4.0, 25.0, "기도는 하나님과의 대화이기 때문입니다."),
        S(2, 25.0, 45.0, "그래서 기도하는 사람은 반드시 응답을 받습니다."),
    ]
    cut, log = verify_and_fix({"core": 2, "start": 0, "end": 2}, sents, 15.0, 60.0, 90.0)
    assert cut is not None
    assert cut["start"] == 1, f"구조 표지가 안 떨어졌다: {log}"


def test_verify_and_fix_rejects_core_out_of_range():
    cut, log = verify_and_fix({"core": 99, "start": 0, "end": 1}, [S(0, 0, 5, "가.")], 5, 60, 90)
    assert cut is None and log


def test_dedupe_cuts_drops_overlapping():
    """겹치는 컷은 앞의 것만 남아야 한다(같은 장면이 후보에 2번 뜨는 문제)."""
    sents = [S(i, i * 10.0, i * 10.0 + 10.0, f"문장{i}.") for i in range(10)]
    cuts = [
        {"core": 1, "start": 0, "end": 4},
        {"core": 2, "start": 1, "end": 4},   # 위와 거의 완전히 겹침 → 탈락
        {"core": 8, "start": 7, "end": 9},   # 안 겹침 → 유지
    ]
    kept = dedupe_cuts(cuts, sents)
    assert [k["start"] for k in kept] == [0, 7]


def test_build_sentences_splits_glued_token():
    """'돼.이'처럼 토큰 가운데 마침표가 박힌 자동자막 토큰은 두 문장으로 갈라져야 한다.
    2026-09-18 실측(1GM): 이 토큰 14개 때문에 문장이 붙어 '그래서 우리가 …' 접속어 훅이 나왔다."""
    tr = Transcript(language="ko", duration_sec=10.0, segments=[Segment(
        start=0.0, end=10.0, text="",
        words=[W(0.0, 1.0, "마음을"), W(1.0, 2.0, "가져야"), W(2.0, 3.0, "돼.이"), W(3.0, 4.0, "이"),
               W(4.0, 5.0, "지역에도"), W(5.0, 6.0, "있습니다.")],
    )])
    sents = build_sentences(tr)
    assert [x.text for x in sents] == ["마음을 가져야 돼.", "이 이 지역에도 있습니다."]
    assert sents[1].start < 3.0 <= sents[1].end  # 뒤 조각 시각이 앞당겨져 있어야 한다


def test_verify_and_fix_repairs_connector_start_backward():
    """첫 문장이 '그래서/그니까'로 시작하면 바로 앞의 깨끗한 문장으로 시작을 옮긴다(hook 3점 원인)."""
    sents = [
        S(0, 0.0, 6.0, "하나님이 우리를 눈여겨 보시는 거예요."),
        S(1, 6.0, 12.0, "그래서 우리가 하나님의 마음을 가져야 돼."),
        S(2, 12.0, 30.0, "이 지역에도 예수 모르는 사람이 있습니다."),
        S(3, 30.0, 40.0, "하나님이 버리셨느냐? 그럴 수 없느니라."),
    ]
    cut, log = verify_and_fix({"core": 3, "start": 1, "end": 3}, sents, 15.0, 60.0, 90.0)
    assert cut is not None and cut["start"] == 0, log


def test_verify_and_fix_repairs_connector_start_forward_after_amen():
    """앞이 '아멘'(생각의 끝)이라 뒤로 못 가면 앞으로 첫 깨끗한 문장으로 옮긴다 — 앞 대지를 끌어오면 안 된다."""
    sents = [
        S(0, 0.0, 6.0, "은혜 베푸신 줄 믿습니다."),
        S(1, 6.0, 7.0, "아멘."),
        S(2, 7.0, 12.0, "그러니까 이게 중요한 거예요."),
        S(3, 12.0, 30.0, "기도하는 사람은 세상에 오염되지 않습니다."),
        S(4, 30.0, 45.0, "예수님은 인기에 오염되지 않으셨어요."),
    ]
    cut, log = verify_and_fix({"core": 3, "start": 2, "end": 4}, sents, 15.0, 60.0, 90.0)
    assert cut is not None and cut["start"] == 3, log


def test_verify_and_fix_strips_filler_start():
    """'예.', '응.' 같은 추임새 문장이 첫 문장이면 뗀다."""
    sents = [
        S(0, 0.0, 1.0, "예."),
        S(1, 1.0, 20.0, "성도는 거룩해야 합니다."),
        S(2, 20.0, 40.0, "거룩은 구별입니다."),
    ]
    cut, log = verify_and_fix({"core": 2, "start": 0, "end": 2}, sents, 15.0, 60.0, 90.0)
    assert cut is not None and cut["start"] == 1, log


def test_trim_lead_words_cuts_connector_from_first_sentence():
    """문장이 최소 단위라 못 버리는 긴 설정 문장은 첫 단어 '그래서'만 단어 시각으로 잘라낸다(쿠오바디스 실측)."""
    tr = Transcript(language="ko", duration_sec=10.0, segments=[Segment(
        start=0.0, end=10.0, text="",
        words=[W(0.0, 0.4, "그래서"), W(0.4, 1.0, "베드로가"), W(1.0, 2.0, "로마에서"), W(2.0, 3.0, "죽임을"),
               W(3.0, 4.0, "당하는데"), W(4.0, 5.0, "영화를"), W(5.0, 6.0, "보면.")],
    )])
    sent = build_sentences(tr)[0]
    start, text = trim_lead_words(sent)
    assert start == 0.4 and text.startswith("베드로가")
    short = build_sentences(Transcript(language="ko", duration_sec=3.0, segments=[Segment(
        start=0.0, end=3.0, text="", words=[W(0, 1, "그래서"), W(1, 2, "믿습니다."), W(2, 3, "아멘.")])]))[0]
    assert trim_lead_words(short) == (short.start, short.text)  # 너무 짧으면 건드리지 않는다


def test_merge_adjacent_cuts_joins_one_flow():
    """설정→반전→착지가 이어지는 한 흐름을 둘로 쪼갠 컷은 합쳐야 한다(1GM '이뻐 죽겠어'+'그럴 수 없느니라')."""
    sents = [S(i, i * 10.0, i * 10.0 + 10.0, f"문장{i}입니다.") for i in range(10)]
    cuts = [{"core": 1, "start": 0, "end": 3, "appeal": "위로", "why": "A"},
            {"core": 5, "start": 4, "end": 6, "appeal": "선언", "why": "B"}]
    merged, log = merge_adjacent_cuts(cuts, sents, 90.0)
    assert len(merged) == 1 and merged[0]["start"] == 0 and merged[0]["end"] == 6
    assert merged[0]["core"] == 1 and merged[0]["appeal"] == "위로"  # 강한 쪽 유지


def test_merge_adjacent_cuts_respects_landing_and_limit():
    """앞 컷이 축복 착지로 끝났거나 합치면 상한을 넘기면 합치지 않는다."""
    sents = [S(i, i * 10.0, i * 10.0 + 10.0, f"문장{i}입니다.") for i in range(12)]
    sents[3] = S(3, 30.0, 40.0, "되시기를 축복합니다.")
    cuts = [{"core": 1, "start": 0, "end": 3}, {"core": 5, "start": 4, "end": 6}]
    merged, _ = merge_adjacent_cuts(cuts, sents, 90.0)
    assert len(merged) == 2
    cuts = [{"core": 1, "start": 0, "end": 5}, {"core": 8, "start": 6, "end": 10}]  # 합치면 110초
    merged, _ = merge_adjacent_cuts(cuts, sents, 90.0)
    assert len(merged) == 2


# ───────────────────────── 자막 줄바꿈 (1줄 폭 규칙) ─────────────────────────

def test_chunk_words_respects_max_units():
    """자막은 화면에 무조건 1줄이어야 한다. max_units를 넘는 줄이 나오면
    libass가 멋대로 2줄로 랩핑한다(실측 불만) — 폭 상한이 지켜지는지 확인."""
    words = [W(i * 0.4, i * 0.4 + 0.35, "가나다라") for i in range(12)]
    max_units = 8.0  # 한글 1자 = 1unit 기준이면 8자 = 2단어
    lines = chunk_words_into_lines(words, max_words_per_line=4, max_units=max_units)
    assert lines
    for ln in lines:
        text = "".join(w.text for w in ln.words)
        assert len(text) <= max_units + 4, f"폭 상한 초과: {text!r}"
    # 단어가 하나도 사라지면 안 된다
    assert sum(len(ln.words) for ln in lines) == len(words)


def test_chunk_words_preserves_all_words():
    """어떤 설정에서도 단어가 유실되면 안 된다(자막이 통째로 빠지는 사고)."""
    words = [W(i * 0.5, i * 0.5 + 0.4, f"단어{i}") for i in range(23)]
    lines = chunk_words_into_lines(words, max_words_per_line=4)
    got = [w.text for ln in lines for w in ln.words]
    assert got == [w.text for w in words]


def test_clamp_lines_non_overlap():
    """자막 줄이 겹쳐 뜨면 화면에 두 줄이 동시에 보인다 — 끝을 다음 시작 앞으로 잘라야."""
    lines = [
        CaptionLine(start=0.0, end=5.0, words=[W(0.0, 5.0, "가")]),
        CaptionLine(start=2.0, end=7.0, words=[W(2.0, 7.0, "나")]),
    ]
    out = _clamp_lines_non_overlap(lines)
    for a, b in zip(out, out[1:]):
        assert a.end <= b.start + 1e-6, f"자막이 겹친다: {a.end} > {b.start}"


# ───────────────── 무음 제거 후 시간 리매핑 (자막 밀림 사고) ─────────────────

def test_remap_after_silence_removal():
    """무음 제거로 영상이 압축되면 자막 시각도 같은 비율로 당겨져야 한다.
    이 리매핑이 빠져서 뒤로 갈수록 자막이 밀린 실측 사고가 있었다."""
    keep = [(0.0, 10.0), (15.0, 25.0)]   # 10~15초(5초)를 버림
    assert _remap_after_silence_removal(0.0, keep) == pytest.approx(0.0)
    assert _remap_after_silence_removal(5.0, keep) == pytest.approx(5.0)
    # 버려진 구간 뒤는 정확히 5초 당겨진다
    assert _remap_after_silence_removal(20.0, keep) == pytest.approx(15.0)
    # 단조 증가여야 한다(뒤로 튀면 자막 순서가 뒤집힌다)
    ts = [_remap_after_silence_removal(t, keep) for t in (0, 3, 9, 16, 20, 24)]
    assert ts == sorted(ts)


def test_intersect_intervals():
    assert _intersect_intervals([(0.0, 10.0)], [(2.0, 4.0), (6.0, 12.0)]) == [(2.0, 4.0), (6.0, 10.0)]
    assert _intersect_intervals([(0.0, 1.0)], [(5.0, 6.0)]) == []


def test_combine_keep_returns_none_for_whole_clip():
    """자를 게 없으면 None(빠른 경로). 여기서 빈 리스트를 돌려주면 select 필터가
    아무것도 안 남겨 영상이 0초가 된다."""
    assert _combine_keep(30.0, 100.0, None, None) is None
    assert _combine_keep(30.0, 100.0, [[100.0, 130.0]], None) is None


def test_combine_keep_converts_user_ranges_to_relative():
    """keep_ranges는 절대초, 내부는 상대초. 이 변환이 어긋나면 엉뚱한 구간이 남는다."""
    out = _combine_keep(30.0, 100.0, [[105.0, 115.0], [120.0, 125.0]], None)
    assert out == [(5.0, 15.0), (20.0, 25.0)]


# ───────────────────────── 자막 세로 위치 (부호 규약) ─────────────────────────

def test_y_position_bottom_is_below_center():
    """bottom이 center보다 아래(=y가 큼)여야 한다. 부호가 뒤집혀 자막이 위로 간 사고가 있었다.
    (config가 지원하는 값은 "bottom" | "center"뿐 — "top"은 없다.)"""
    res = (1080, 1920)
    y_center = _y_position(res, "center", 0.2)
    y_bottom = _y_position(res, "bottom", 0.2)
    assert y_bottom > y_center, "자막 bottom이 center보다 위에 있다 — 부호 뒤집힘"
    assert 0 < y_center < res[1] and 0 < y_bottom < res[1]
    # 하단 안전영역(플랫폼 UI) 안으로 들어가면 안 된다
    assert y_bottom < res[1] * (1 - 0.2) + 1


# ───────────────────────── ASS 시간 이동 (실제결과 미리보기) ─────────────────

def test_shift_ass_times_moves_and_drops():
    ass = (
        "[Events]\n"
        "Dialogue: 0,0:00:05.00,0:00:07.00,Cap,,0,0,0,,안녕\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Cap,,0,0,0,,지나감\n"
    )
    out = shift_ass_times(ass, -4.4)
    assert "0:00:00.60,0:00:02.60" in out      # 5.0→0.6로 이동
    assert "지나감" not in out                  # 끝이 0 이하 → 제거
    assert "[Events]" in out                    # 헤더는 보존


def test_shift_ass_times_clamps_negative_start():
    ass = "Dialogue: 0,0:00:01.00,0:00:09.00,Cap,,0,0,0,,걸침\n"
    out = shift_ass_times(ass, -3.0)
    assert out.startswith("Dialogue: 0,0:00:00.00,0:00:06.00,")


# ───────────────────────── 점수 계산 (결정론) ─────────────────────────

def test_compute_scores_is_multiplicative():
    """한 축이 낮으면 통합 점수가 확 떨어져야 한다(평균이 아니라 곱셈적)."""
    allhigh = compute_scores({"core_score": 9, "hook": 9, "retention": 9, "emotion": 9,
                              "relatability": 9, "payoff": 9, "quotability": 9})
    lowcore = compute_scores({"core_score": 2, "hook": 9, "retention": 9, "emotion": 9,
                              "relatability": 9, "payoff": 9, "quotability": 9})
    assert allhigh["score"] > lowcore["score"] * 1.5


def test_compute_scores_hook_gate():
    """hook이 낮으면 나머지가 아무리 좋아도 viral이 깎여야 한다(첫 2초가 죽은 클립)."""
    good = compute_scores({"core_score": 8, "hook": 9, "retention": 8, "emotion": 8,
                           "relatability": 8, "payoff": 8, "quotability": 8})
    weak = compute_scores({"core_score": 8, "hook": 2, "retention": 8, "emotion": 8,
                           "relatability": 8, "payoff": 8, "quotability": 8})
    assert weak["viral_score"] < good["viral_score"]
    assert 0 <= weak["score"] <= 100


def test_compute_scores_is_deterministic():
    r = {"core_score": 7, "hook": 6, "retention": 8, "emotion": 5,
         "relatability": 7, "payoff": 6, "quotability": 4}
    assert compute_scores(dict(r)) == compute_scores(dict(r))


# ───────────────────────── clips.json 저장/로드 ─────────────────────────

def _clip(**kw) -> Clip:
    base = dict(start=10.0, end=40.0, title="제목", caption="본문", hashtags=["#a"], reason="이유")
    base.update(kw)
    return Clip(**base)


def test_clips_json_roundtrip_preserves_edits():
    """편집 필드(자막·트림·스타일)가 저장→로드에서 유실되면 사용자의 작업이 날아간다."""
    d = Path(tempfile.mkdtemp()) / "clips.json"
    c = _clip(
        caption_overrides=[{"start": 11.0, "end": 13.0, "text": "고친 자막"}],
        trimmed=True, caption_box=True, caption_box_radius=55.0,
        keep_ranges=[[10.0, 20.0], [30.0, 40.0]], playback_speed=1.2,
    )
    save_clips_json([c], d)
    got = load_clips_json(d)[0]
    assert got.caption_overrides[0]["text"] == "고친 자막"
    assert got.trimmed is True and got.caption_box is True
    assert got.caption_box_radius == 55.0
    assert got.keep_ranges == [[10.0, 20.0], [30.0, 40.0]]
    assert got.playback_speed == 1.2


def test_clips_json_ignores_unknown_fields():
    """구버전으로 롤백하거나 필드를 정리해도 기존 작업물이 열려야 한다.
    예전 Clip(**c)는 모르는 키 하나에 TypeError로 전부 못 열었다."""
    d = Path(tempfile.mkdtemp()) / "clips.json"
    save_clips_json([_clip()], d)
    raw = json.loads(d.read_text(encoding="utf-8"))
    raw[0]["field_from_the_future"] = {"nested": 1}
    d.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    assert load_clips_json(d)[0].title == "제목"


def test_save_clips_json_is_atomic_and_keeps_backup():
    """중간에 죽어도 작업물이 통째로 날아가면 안 된다: tmp 잔여물 없음 + .bak 보존."""
    d = Path(tempfile.mkdtemp()) / "clips.json"
    save_clips_json([_clip(title="첫번째")], d)
    save_clips_json([_clip(title="두번째")], d)
    assert load_clips_json(d)[0].title == "두번째"
    assert d.with_name(d.name + ".bak").exists()
    assert not d.with_name(d.name + ".tmp").exists()
    assert json.loads(d.with_name(d.name + ".bak").read_text(encoding="utf-8"))[0]["title"] == "첫번째"


# ───────────────────────── 모델 ID ─────────────────────────

def test_sanitize_rejects_arbitrary_model_string():
    """UI에서 온 임의 문자열이 그대로 claude --model로 넘어가면 안 된다."""
    assert sanitize("; rm -rf /") == ""
    assert sanitize("") == ""
    assert sanitize(ANALYSIS_MODEL) == ANALYSIS_MODEL
    assert sanitize(f"  {EXECUTION_MODEL}  ") == EXECUTION_MODEL


def test_model_policy_all_opus():
    """모델 정책(2026-10-27 사용자 결정): 분석·자막·번역·제목·채점 전부 Opus.
    한 곳에서만 정의되므로 여기서 정책 자체를 못 박아 둔다."""
    assert "opus" in ANALYSIS_MODEL
    assert "opus" in EXECUTION_MODEL
    assert ANALYSIS_MODEL in ALLOWED_MODELS and EXECUTION_MODEL in ALLOWED_MODELS


def _lines_text(words, wpl=3, max_units=13.5):
    return [" ".join(w.text for w in ln.words)
            for ln in chunk_words_into_lines(words, max_words_per_line=wpl, max_units=max_units)]


def test_chunk_keeps_modifier_with_its_noun():
    """2026-09-21 신고: "의미가 통하는 데까지 끊어야 하는데 이상하게 잘린다".
    창이 3단어로 고정돼 '우리 / 교회를', '이런 / 식으로'처럼 꾸미는 말과 꾸밈받는
    말이 갈라졌다 — 폭이 허락하면 몇 단어 더 봐서 의미 경계에서 끊어야 한다."""
    words = [W(i * 0.4, i * 0.4 + 0.35, t) for i, t in enumerate(
        ["박", "목사님이", "우리", "교회를", "부임하셨을", "때"])]
    for line in _lines_text(words):
        assert not line.endswith("우리"), f"관형어 뒤에서 끊겼다: {line!r}"


def test_chunk_keeps_dependent_noun_and_obligation():
    """'가까우신 / 거로', '해야 / 할'처럼 앞말에 붙어야 뜻이 사는 자리에서 끊지 않는다."""
    words = [W(i * 0.4, i * 0.4 + 0.35, t) for i, t in enumerate(
        ["우리", "교회가", "해야", "할", "일이", "있다는", "거예요"])]
    for line in _lines_text(words):
        assert not line.endswith("해야"), f"의무 표현이 갈라졌다: {line!r}"
    words = [W(i * 0.4, i * 0.4 + 0.35, t) for i, t in enumerate(
        ["굉장히", "가까우신", "거로", "미국을", "가니까"])]
    for line in _lines_text(words):
        assert not line.endswith("가까우신"), f"의존명사 앞에서 끊겼다: {line!r}"


# ─────────────────── 싱크 맞추기 뒤 빈 칸 정리 ───────────────────

def test_tighten_caption_lines_fills_gaps_and_drops_empty():
    """2026-09-21 신고: "싱크 맞추기 하면 빈 칸도 자동으로 없애고 시간이 딱딱 박혀야".
    빈 줄 삭제 + 줄 사이 빈 칸 메우기(앞 줄 끝을 늘림 — 뒤 줄을 앞당기면 '선행 싱크'가
    되므로 절대 금지) + 겹침 제거."""
    from types import SimpleNamespace

    from src.web_app import _tighten_caption_lines

    clip = SimpleNamespace(start=10.0, end=20.0)
    lines = [
        {"start": 10.4, "end": 11.0, "text": "첫 줄"},
        {"start": 13.0, "end": 14.0, "text": "  "},          # 빈 줄 → 삭제
        {"start": 14.0, "end": 15.0, "text": "둘째 줄"},
        {"start": 14.5, "end": 16.0, "text": "셋째 줄"},      # 겹침
    ]
    out, dropped, filled = _tighten_caption_lines(lines, clip)
    assert dropped == 1
    assert [x["text"] for x in out] == ["첫 줄", "둘째 줄", "셋째 줄"]
    assert out[0]["start"] == 10.0            # 앞 빈 칸(0.4초)은 첫 줄을 당겨 메움
    assert out[-1]["end"] == 20.0             # 뒤는 클립 끝까지
    starts = [x["start"] for x in out]
    assert starts[1] == 14.0 and starts[2] == 14.5   # 시작은 절대 앞당기지 않는다
    for a, b in zip(out, out[1:]):
        assert abs(a["end"] - b["start"]) < 0.06, f"빈 칸/겹침이 남았다: {a} {b}"
    assert filled >= 1


# ---------------------------------------------------------------------------
# 2026-09-21 선정 개편: 점프컷(skip→keep_ranges) · 약한 훅 · 성경 인물 필터
#
# 배경: "재밌는/교훈 있는 부분을 못 잡는다"가 반복됐는데 매번 프롬프트만 고치고 감으로 판정했다.
# 이제 정답지(output/_eval/ground_truth.json — 실제로 터진 명성교회 쇼츠를 원본 설교에 역정렬한 것)가
# 있으므로, **검증된 상위 클립을 우리 필터가 죽이지 않는가**를 모델 호출 없이 못 박는다.
# ---------------------------------------------------------------------------
from src.main import _sync_keep_ranges  # noqa: E402
from src.sermon_cut import (  # noqa: E402
    Sentence,
    _BIBLE_NAME_RE,
    _eff_dur,
    _is_weak_hook,
    bible_story_reason,
    cut_keep_ranges,
    kept_runs,
    verify_and_fix,
)

GROUND_TRUTH = Path("output/_eval/ground_truth.json")


def _sent(idx: int, start: float, end: float, text: str) -> Sentence:
    return Sentence(idx, start, end, text)


@pytest.mark.parametrize(
    "text,expected",
    [
        # 실측 사고: 6.9천 조회수 '장바구니' 쇼츠가 "반드시 필요한 사람인데"의 '요한'에 걸려 제외될 뻔했다.
        ("그거 외에도 반드시 필요한 사람인데", None),
        ("중요한 것은 이것입니다", None),
        ("우리가 원하는 자유다", None),
        ("요한복음 3장 16절", None),   # 책 이름은 인물 서사가 아니다
        ("욥바에서 환상을 봤어요", None),   # 지명(욥바)이지 욥이 아니다
        ("신학교에서 배운 것", None),      # '에서'는 조사
        ("엘리베이터도 하나 없는", None),
        ("베드로가 로마를 떠났습니다", "베드로"),
        ("요나가 니느웨에 가기 싫어", "요나"),
        ("사도 요한이 기록하기를", "요한"),
    ],
)
def test_bible_name_regex_no_false_positives(text: str, expected: str | None) -> None:
    m = _BIBLE_NAME_RE.search(text)
    assert (m.group(1) if m else None) == expected


@pytest.mark.skipif(not GROUND_TRUTH.exists(), reason="정답지 없음 (scripts/build_ground_truth.py)")
def test_proven_hit_shorts_survive_filters() -> None:
    """실제로 터진 쇼츠(5천~7천 조회수) 전부가 성경 인물 필터를 통과해야 한다.

    필터를 세게 만들 때마다 이 테스트로 '검증된 승자를 죽이는지'를 먼저 본다."""
    from src.sermon_cut import build_sentences
    from src.youtube_captions import parse_json3_to_transcript

    gt = json.loads(GROUND_TRUTH.read_text(encoding="utf-8"))
    cap_dir = Path("output/_eval/captions")
    cache: dict[str, list[Sentence]] = {}
    dropped = []
    for short_id, g in gt.items():
        path = cap_dir / f"{g['sermon']}.ko.json3"
        if not path.exists():
            pytest.skip(f"자막 없음: {path}")
        sents = cache.setdefault(g["sermon"], build_sentences(parse_json3_to_transcript(path, 0)))
        idx = [s.idx for s in sents if s.start >= g["start"] - 1 and s.end <= g["end"] + 1]
        assert idx, f"{short_id}: 정답 구간을 문장에 매핑하지 못함"
        cut = {"core": idx[len(idx) // 2], "start": idx[0], "end": idx[-1], "scene": "", "thesis": ""}
        why = bible_story_reason(cut, sents)
        if why:
            dropped.append(f"{short_id}({g['views']}회): {why}")
    assert not dropped, "검증된 상위 클립이 필터에 걸렸다:\n" + "\n".join(dropped)


def test_weak_hook_rejects_year_and_long_sentences() -> None:
    # 실측 zvsOYhjdmks: "2006년도 12월에 이곳에 성전 부지를 매입하고…"가 훅이 돼 hook 3점.
    assert _is_weak_hook("2006년도 12월에 이곳에 성전 부지를 매입하고 성전을 건축하는")
    # 실측 S65: 40단어짜리 한 문장이 29초 동안 이어진다 — 끝이 물음표여도 첫 3초가 죽는다
    assert _is_weak_hook("복음을 " + "들고 태평양을 건너 " * 13 + "보셨습니까?")
    assert _is_weak_hook("1971년 7월 중순에 상경하셔서")
    assert not _is_weak_hook("전도하면 될 거라고 생각했어요.")
    assert not _is_weak_hook("인생의 연조가 저절로 깊어지는 것은 아니지 않습니까?")


def _story_sentences() -> list[Sentence]:
    """설정 → (빼도 되는 부연) → 펀치 → 착지. 문장마다 10초."""
    texts = [
        "여러분 이런 경험 있으시죠?",              # 0 훅
        "제가 그때 참 힘들었습니다.",               # 1
        "이거는 사실 부연 설명입니다.",             # 2 (skip 대상)
        "덧붙이자면 그렇다는 겁니다.",              # 3 (skip 대상)
        "제 친구가 저한테 이렇게 말하더라고요.",       # 4 펀치
        "우리는 다 갖고 있어도 더 원합니다.",        # 5 core
        "그런 은혜가 있기를 축복합니다.",           # 6 착지
    ]
    return [_sent(i, i * 10.0, i * 10.0 + 9.5, t) for i, t in enumerate(texts)]


def test_jump_cut_removes_middle_and_keeps_length() -> None:
    sents = _story_sentences()
    raw = {"core": 5, "start": 0, "end": 6, "skip": [[2, 3]], "appeal": "교훈"}
    cut, log = verify_and_fix(raw, sents, 20, 60, 90, max_span_sec=180)
    assert cut is not None, log
    assert [list(s) for s in cut["skip"]] == [[2, 3]]
    assert kept_runs(cut["start"], cut["end"], [(2, 3)]) == [(0, 1), (4, 6)]
    # 원본 69.5초(0.0~69.5) → 가운데 두 문장을 들어내면 19.5 + 29.5 = 49.0초
    assert round(_eff_dur(sents, cut["start"], cut["end"], [(2, 3)]), 1) == 49.0
    ranges = cut_keep_ranges(cut, sents)
    assert len(ranges) == 2 and ranges[0][1] < ranges[1][0]


def test_jump_cut_blocks_dangling_reference() -> None:
    """'어색한 짜깁기'의 진짜 신호: 이어붙인 뒤 문장이 **잘려나간 것**을 가리킬 때.

    2026-09-22, 실제로 터진 쇼츠의 이음새 39곳을 대조한 결과 37곳(95%)이 이 조건을 지켰다."""
    sents = _story_sentences()
    sents[4] = _sent(4, 40.0, 49.5, "그 사장님이 저한테 이렇게 말하더라고요.")
    sents[2] = _sent(2, 20.0, 29.5, "그때 어떤 사장님을 만났습니다.")
    # '사장님'이 잘려나가는 구간 안에만 있으면 → skip 무시
    cut, log = verify_and_fix({"core": 5, "start": 0, "end": 6, "skip": [[2, 3]]}, sents, 20, 60, 90)
    assert cut is not None and cut["skip"] == [], log
    # '사장님'이 남는 구간(S1)에 이미 나왔으면 → 이어붙여도 가리킬 대상이 있으므로 허용
    sents[1] = _sent(1, 10.0, 19.5, "제가 그때 어떤 사장님을 만났습니다.")
    cut2, log2 = verify_and_fix({"core": 5, "start": 0, "end": 6, "skip": [[2, 3]]}, sents, 20, 60, 90)
    assert cut2 is not None and cut2["skip"] == [[2, 3]], log2


def test_jump_cut_allows_connective_after_seam() -> None:
    """뒤 문장이 "그런데/근데/그래서"로 시작해도 막지 않는다.

    예전엔 무조건 막았는데, 실제로 터진 쇼츠의 이음새 8곳(21%)이 바로 이 모양이고 전부 자연스러웠다
    (접속어가 가리키는 건 잘려나간 부분이 아니라 '남아 있는 앞 문장'이기 때문). 이 규칙을 되살리지 말 것."""
    sents = _story_sentences()
    sents[4] = _sent(4, 40.0, 49.5, "그런데 살아남는 사람이 있습니다.")
    cut, log = verify_and_fix({"core": 5, "start": 0, "end": 6, "skip": [[2, 3]]}, sents, 20, 60, 90)
    assert cut is not None and cut["skip"] == [[2, 3]], log


def test_jump_cut_rejects_unnatural_seams() -> None:
    """나머지 이음새 금지 조건 — 전부 실제 이음새 39곳에서 위반 0건이었던 것들."""
    # (1) 앞 문장이 말이 안 끝났는데 뒤를 들어냄
    sents = _story_sentences()
    sents[1] = _sent(1, 10.0, 19.5, "제가 그때 참 힘들었는데,")
    cut, log = verify_and_fix({"core": 5, "start": 0, "end": 6, "skip": [[2, 3]]}, sents, 20, 60, 90)
    assert cut is not None and cut["skip"] == [], log
    # (2) 뒤 문장이 순서 표지 — 앞 항목이 잘리면 말이 안 된다
    sents = _story_sentences()
    sents[4] = _sent(4, 40.0, 49.5, "둘째, 우리가 기억할 것이 있습니다.")
    cut2, log2 = verify_and_fix({"core": 5, "start": 0, "end": 6, "skip": [[2, 3]]}, sents, 20, 60, 90)
    assert cut2 is not None and cut2["skip"] == [], log2
    # (3) 핵심 문장은 절대 못 뺀다
    sents = _story_sentences()
    cut3, _ = verify_and_fix({"core": 5, "start": 0, "end": 6, "skip": [[5, 5]]}, sents, 20, 60, 90)
    assert cut3 is not None and cut3["skip"] == []


def test_sync_keep_ranges_follows_boundary_snap() -> None:
    """렌더의 끝 스냅이 clip.end를 늘리면 마지막 점프컷 구간도 따라 늘어나야 한다.
    (안 그러면 '말이 중간에 끊긴다'를 고치는 스냅이 점프컷 클립에서만 조용히 무효화된다.)"""
    clip = Clip(start=100.0, end=140.0, title="t", caption="", hashtags=[], reason="")
    clip.keep_ranges = [[100.0, 110.0], [120.0, 140.0]]
    clip.end = 143.0
    _sync_keep_ranges(clip, 100.0, 140.0)
    assert clip.keep_ranges == [[100.0, 110.0], [120.0, 143.0]]

    clip2 = Clip(start=100.0, end=140.0, title="t", caption="", hashtags=[], reason="")
    clip2.keep_ranges = [[100.0, 110.0], [120.0, 140.0]]
    clip2.start = 98.0
    _sync_keep_ranges(clip2, 100.0, 140.0)
    assert clip2.keep_ranges == [[98.0, 110.0], [120.0, 140.0]]

    # 스냅이 커서 첫 조각이 통째로 사라지면 점프컷을 포기하고 통짜로 돌아간다
    clip3 = Clip(start=100.0, end=140.0, title="t", caption="", hashtags=[], reason="")
    clip3.keep_ranges = [[100.0, 110.0], [120.0, 140.0]]
    clip3.start = 125.0
    _sync_keep_ranges(clip3, 100.0, 140.0)
    assert clip3.keep_ranges == []


def test_clip_duration_sec_uses_keep_ranges() -> None:
    """후보 목록의 'N초' 라벨은 원본 구간이 아니라 실제 재생 길이여야 한다."""
    clip = Clip(start=100.0, end=200.0, title="t", caption="", hashtags=[], reason="")
    assert clip.duration_sec == 100.0
    clip.keep_ranges = [[100.0, 130.0], [160.0, 200.0]]
    assert clip.duration_sec == 70.0


def test_filler_prefixed_sentence_can_be_a_hook() -> None:
    """말버릇 한 단어("아") 때문에 설정 문장을 통째로 버리면 안 된다.

    2026-09-22 실측(mjg0tcadzjY): "아 하나님께서 원하시면 나도 원하죠."가 버려져, 그걸 반박하는
    크레센도("여러분, 그렇지 않습니다 → 예배를 원하시는데 우리는 별로…")만 남아 반박 대상이 사라졌다.
    렌더 직전 trim_lead_words가 그 단어만 잘라내므로 선정에서 버릴 이유가 없다."""
    from src.sermon_cut import _is_dirty_start, trim_lead_words

    assert not _is_dirty_start("아 하나님께서 원하시면 나도 원하죠.")
    assert _is_dirty_start("아멘.")                      # 문장 전체가 추임새면 여전히 버린다
    assert _is_dirty_start("그래서 우리가 그렇게 해야 합니다.")   # 접속어 시작은 여전히 더럽다

    sent = Sentence(0, 10.0, 14.0, "아 하나님께서 원하시면 나도 원하죠.",
                    words=[(10.0, 10.3, "아"), (10.3, 11.0, "하나님께서"), (11.0, 12.0, "원하시면"),
                           (12.0, 13.0, "나도"), (13.0, 14.0, "원하죠.")])
    start, text = trim_lead_words(sent)
    assert start == 10.3 and text.startswith("하나님께서")


def test_verify_drops_clips_below_config_minimum() -> None:
    """하한은 config min_duration_sec 그대로 적용한다(예전 0.8배 여유가 30초대 반쪽 후보를 통과시켰다)."""
    sents = [Sentence(i, i * 10.0, i * 10.0 + 9.5, f"문장 {i}번입니다 여러분.") for i in range(4)]
    cut, log = verify_and_fix({"core": 1, "start": 0, "end": 2}, sents, 30, 60, 90)
    assert cut is None and any("하한" in m for m in log)
    cut2, _ = verify_and_fix({"core": 1, "start": 0, "end": 3}, sents, 30, 60, 90)
    assert cut2 is not None


def test_bible_filter_uses_hook_not_model_summary() -> None:
    """성경 인물 필터는 '클립이 인물로 시작하는가'로 판정한다 — 모델이 쓴 요약문(scene)은 보지 않는다.

    2026-09-22 실측: 5,200회로 검증된 "아무것도 보이지 않을 때"가 요약에 '요나'가 들어갔다는 이유로
    제외됐다. 실제 클립은 "도와줄 사람이 하나도 없는 상황"으로 시작하고 요나는 근거로 잠깐 나올 뿐이다.
    반대로 "베드로가 로마를 떠나…"처럼 인물로 시작하는 클립은 계속 걸러야 한다."""
    from src.sermon_cut import bible_story_reason

    # (a) 인물로 시작 → 제외
    story = [
        _sent(0, 0.0, 9.5, "베드로가 박해를 피해 로마를 떠나고 있었습니다."),
        _sent(1, 10.0, 19.5, "그때 예수님이 마주 걸어오셨어요."),
        _sent(2, 20.0, 29.5, "주여 어디로 가시나이까 하고 물었습니다."),
        _sent(3, 30.0, 39.5, "우리도 그 길을 걸어야 합니다."),
    ]
    assert "훅에" in bible_story_reason({"core": 3, "start": 0, "end": 3, "scene": "무관한 요약"}, story)

    # (b) 상황으로 시작하고 인물은 근거로만 → 통과 (요약문에 인물 이름이 있어도)
    support = [
        _sent(0, 0.0, 9.5, "지금 어려운데 옆에 도와줄 사람이 하나도 없습니까?"),
        _sent(1, 10.0, 19.5, "아무리 둘러봐도 방법이 안 보일 때가 있습니다."),
        _sent(2, 20.0, 29.5, "요나가 바다에 뛰어들 때도 큰 물고기가 보이지 않았어요."),
        _sent(3, 30.0, 39.5, "보이지 않는다고 없는 게 아닙니다."),
        _sent(4, 40.0, 49.5, "반드시 예비하신 길이 있을 줄로 믿습니다."),
    ]
    assert bible_story_reason(
        {"core": 4, "start": 0, "end": 4, "scene": "요나 이야기", "thesis": "요나처럼"}, support
    ) == ""


def test_enumeration_detection_mid_sentence_and_noun_modifiers():
    """나열형 교훈(2026-09-27): 1번은 문장 중간에서 나오는 게 보통, '둘째 아들'·'세 번째 주일'은 나열이 아니다."""
    from src.sermon_cut import Sentence, _enum_number, find_enumerations

    assert _enum_number("성령이 오시면 첫째 권능을 받아요.") == 1
    assert _enum_number("자, 둘째로 우리는") == 2
    assert _enum_number("둘째 아들이 돌아왔습니다") == 0
    assert _enum_number("오늘 9월 세 번째 주일이며") == 0
    texts = ["오늘 세 가지로 말씀합니다 첫째는 겸손입니다.", "예화", "두 번째는 온유입니다.", "예화", "세 번째는 사랑입니다."]
    ss = [Sentence(idx=i, start=i * 60.0, end=i * 60.0 + 5, text=t, words=[]) for i, t in enumerate(texts)]
    assert find_enumerations(ss) == [([0, 2, 4], True)]


def test_jumpcut_gap_captions_are_dropped_and_remapped():
    """점프컷으로 들어낸 구간의 자막은 버리고, 남은 줄은 잘린 타임라인 시각으로(2026-09-27 실신고)."""
    from src.captions import CaptionLine, Word, _apply_keep_to_lines, _in_keep

    keep = [(0.0, 10.0), (20.0, 30.0)]
    assert _in_keep(12.0, 14.0, keep) is None
    lines = [
        CaptionLine(start=1.0, end=3.0, words=[Word(1.0, 3.0, "앞")]),
        CaptionLine(start=12.0, end=15.0, words=[Word(12.0, 15.0, "잘린")]),
        CaptionLine(start=21.0, end=23.0, words=[Word(21.0, 23.0, "뒤")]),
    ]
    out = _apply_keep_to_lines(lines, keep)
    assert [w.text for ln in out for w in ln.words] == ["앞", "뒤"]
    assert abs(out[1].start - 11.0) < 1e-6


def test_skip_restored_when_clip_fits_without_it():
    """안 잘라도 60초 안이면 내용 문장 skip은 되살린다(땅끝 마을 사례: 59초인데 착지 근거 문장을 뺐다)."""
    from src.sermon_cut import Sentence, _restore_costly_skips

    ss = [Sentence(idx=i, start=i * 10.0, end=i * 10.0 + 9.5, text=f"문장 내용 {i}입니다.", words=[]) for i in range(6)]
    log: list = []
    assert _restore_costly_skips({}, [(3, 3)], ss, 0, 5, 60.0, 90.0, log) == []
    ss[3] = Sentence(idx=3, start=30.0, end=39.5, text="응.", words=[])
    assert _restore_costly_skips({}, [(3, 3)], ss, 0, 5, 60.0, 90.0, []) == [(3, 3)]


def test_retention_csv_hook_cliff_and_source_mapping():
    """지속률 CSV: 3초 경계를 걸친 하락은 훅 이탈로, 중간 급락은 원본 시각+그때 한 말로 잡는다(점프컷 구간 건너뜀)."""
    from src.retention import analyze, output_to_source, parse_retention_csv

    csv_text = "Video position,Audience retention\n" + "\n".join(
        f"{i / 100},{1 - (0.45 if i >= 4 else 0) - (0.1 if i >= 40 else 0):.2f}" for i in range(101))
    pts = parse_retention_csv(csv_text)
    assert pts[0] == (0.0, 100.0)
    ranges = [[100.0, 120.0], [200.0, 240.0]]   # 60초 본편, 점프컷
    assert output_to_source(25.0, ranges, 60.0) == 205.0
    segs = [{"start": 203.0, "end": 206.0, "text": "", "words": [{"start": 203.0, "end": 204.0, "text": "그러나"}]}]
    a = analyze(pts, 62.0, outro_sec=2.0, ranges=ranges, segments=segs)
    assert a["hook_leak"] == 45.0
    assert len(a["cliffs"]) == 1 and a["cliffs"][0]["lost"] == 10.0
    assert "그러나" in a["cliffs"][0]["said"]


def test_facetrack_expr_depth_stays_shallow_for_long_clips():
    """얼굴추적 크롭 식: 선형 nested if는 키프레임 ~100개(50초+)에서 ffmpeg 중첩 한도를 넘어
    렌더가 -22로 실패했다. 균형 트리로 깊이가 log n이어야 하고 값은 구간 선형보간 그대로."""
    from src.facetrack import build_crop_x_expr

    centers = [(i * 0.5, (i % 7) / 7) for i in range(200)]   # 100초, 2fps
    expr = build_crop_x_expr(centers, 1920.0, 1080.0, 840.0)
    depth = mx = 0
    for ch in expr:
        depth += (ch == "(") - (ch == ")")
        mx = max(mx, depth)
    assert mx < 40

    def ev(t):
        e = expr.replace("if(", "IF(").replace("lt(", "LT(").replace("gte(", "GTE(")
        return eval(e, {"IF": lambda c, a, b: a if c else b, "LT": lambda a, b: a < b,
                        "GTE": lambda a, b: a >= b, "t": t})
    x = lambda fx: max(0.0, min(840.0, fx * 1920 - 540))
    assert ev(-1.0) == pytest.approx(x(0.0), abs=0.1)
    assert ev(10.25) == pytest.approx((x(centers[20][1]) + x(centers[21][1])) / 2, abs=0.1)
    assert ev(500.0) == pytest.approx(x(centers[-1][1]), abs=0.1)


def test_merge_render_bounds_saves_keep_ranges_and_skips_edited():
    """렌더 병합: 스냅으로 옮긴 keep_ranges도 저장해야(안 하면 다음 렌더에서 끝이 다시 잘림),
    렌더 중 사용자가 경계를 바꾼 클립은 덮어쓰지 않고, 기록 안 된(실패한) 클립은 그대로 둔다."""
    from src.main import _merge_render_bounds

    mk = lambda s, e, kr=None: Clip(start=s, end=e, title="t", caption="", hashtags=[], reason="",
                                    keep_ranges=kr or [])
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "clips.json"
        save_clips_json([mk(10, 40, [[10, 20], [30, 40]]), mk(50, 80), mk(100, 130)], p)
        orig = {0: (10, 40), 1: (50, 80), 2: (100, 130)}
        # 1번은 렌더 중 사용자가 편집함, 2번은 렌더 실패(기록 없음)
        cur = load_clips_json(p); cur[1].start = 55; save_clips_json(cur, p)
        _merge_render_bounds(p, {0: (10, 43.5, [[10, 20], [30, 43.5]]), 1: (50, 82, [])}, orig)
        out = load_clips_json(p)
        assert (out[0].end, out[0].keep_ranges) == (43.5, [[10, 20], [30, 43.5]])
        assert (out[1].start, out[1].end) == (55, 80)
        assert (out[2].start, out[2].end) == (100, 130)


def test_model_output_robustness_scores_and_lists():
    """모델 출력 하나가 이상해도 선정 전체가 죽지 않는다: "8점"/"높음" 점수, 문자열 해시태그,
    start 누락 클립(그 클립만 건너뜀)."""
    from src.highlights import _as_str_list, _validate_and_build_clips
    from src.scoring import compute_scores

    r = compute_scores({"core_score": "8점", "hook": "8/10", "retention": "높음"})
    assert r["core_score"] == 8.0 and r["subscores"]["hook"] == 8.0 and r["subscores"]["retention"] == 5.0
    assert _as_str_list("#설교 #은혜") == ["#설교", "#은혜"]
    assert _as_str_list("그래도, 괜찮아", split=False) == ["그래도, 괜찮아"]
    assert _as_str_list(["a", " ", "b"]) == ["a", "b"]
    raw = [{"end": 50}, "garbage", {"start": "x", "end": 9},
           {"start": 10, "end": 50, "title": "t", "hashtags": "#a #b", "core_score": "7점"}]
    clips = _validate_and_build_clips(raw, 600.0, 20, 60, 90)
    assert len(clips) == 1 and clips[0].hashtags == ["#a", "#b"] and clips[0].core_score == 7.0


def test_atomic_write_and_corrupt_feedback_tolerated():
    """반쯤 쓴 feedback.json 하나가 모든 선정을 멈추던 문제: 읽기는 빈 목록으로 진행, 쓰기는 원자적(임시파일 안 남김)."""
    from src.feedback import load_feedback
    from src.fsutil import atomic_write_text

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "feedback.json"
        p.write_text('[{"video_id":', encoding="utf-8")
        assert load_feedback(p) == []
        atomic_write_text(p, "[]")
        assert p.read_text(encoding="utf-8") == "[]"
        assert [x.name for x in Path(d).iterdir()] == ["feedback.json"]


def test_clip_uid_assigned_on_save_and_kept():
    """편집 저장 대조용 uid: 저장 때 비어 있으면 부여, 다시 읽고 저장해도 유지(재선정 시엔 새 Clip이라 새 uid)."""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "clips.json"
        save_clips_json([Clip(start=1, end=30, title="a", caption="", hashtags=[], reason="")], p)
        u = load_clips_json(p)[0].uid
        assert len(u) == 12
        cs = load_clips_json(p); cs[0].title = "b"; save_clips_json(cs, p)
        assert load_clips_json(p)[0].uid == u


def test_transcript_reuse_rules_and_reselect_backup():
    """빈 전사·설교(VAD) 전사를 찬양에 재사용하지 않고, 재선정 백업/렌더 이동은 저장 성공 시점에만."""
    from src.main import _load_reusable_transcript, _replace_clips_json, _write_transcript_meta

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        tp = d / "transcript.json"
        tp.write_text(json.dumps({"segments": [], "language": "ko", "duration_sec": 10}), encoding="utf-8")
        assert _load_reusable_transcript(tp, "sermon") is None
        seg = {"start": 0, "end": 2, "text": "안녕", "words": [{"start": 0, "end": 2, "text": "안녕"}]}
        tp.write_text(json.dumps({"segments": [seg], "language": "ko", "duration_sec": 10}), encoding="utf-8")
        _write_transcript_meta(tp, vad=True)
        assert _load_reusable_transcript(tp, "sermon") is not None
        assert _load_reusable_transcript(tp, "praise") is None
        _write_transcript_meta(tp, vad=False)
        assert _load_reusable_transcript(tp, "praise") is not None

        (d / "clips").mkdir()
        (d / "clips" / "short_1.mp4").write_text("x")
        mk = lambda s: Clip(start=s, end=s + 30, title="t", caption="", hashtags=[], reason="")
        _replace_clips_json(d, [mk(1)])            # 처음: 백업할 것 없음
        assert (d / "clips" / "short_1.mp4").exists()
        _replace_clips_json(d, [mk(100)])          # 교체: 옛 렌더는 backup_*로 이동, 옛 후보는 .bak
        assert not (d / "clips" / "short_1.mp4").exists()
        assert list(d.glob("clips.*.bak.json")) and list((d / "clips").glob("backup_*/short_1.mp4"))
        assert load_clips_json(d / "clips.json")[0].start == 100


def test_display_text_neutralizes_ass_specials():
    r"""자막·제목에 '{…}'·'\N'이 섞이면 ASS가 오버라이드/줄바꿈으로 먹어 글자가 사라졌다."""
    from src.captions import _display_text

    assert _display_text("{은혜}\\N입니다.\r") == "｛은혜｝＼N입니다"
    assert _display_text(_display_text("{a}")) == "｛a｝"   # 두 번 거쳐도 그대로
    assert _display_text("그래요?") == "그래요?"


def test_overlapping_keep_ranges_are_merged():
    """겹친 점프컷 구간: select는 한 번만 남기는데 리매핑·길이는 두 번 세어 자막이 밀렸다."""
    from src.highlights import clip_effective_duration, merge_ranges

    assert merge_ranges([[20, 30], [10, 25], [40, 50]]) == [[10, 30], [40, 50]]
    assert _combine_keep(60.0, 100.0, [[110, 125], [120, 130]], None) == [(10.0, 30.0)]
    c = Clip(start=110, end=130, title="t", caption="", hashtags=[], reason="", keep_ranges=[[110, 125], [120, 130]])
    assert clip_effective_duration(c) == 20.0


def test_extract_json_array_tolerates_prose_and_bare_fence():
    """배열 앞 산문에 '[청중 웃음]' 같은 대괄호가 있거나 펜스가 ```만이면 통째 파싱이 실패해 호출 전체가 죽었다."""
    from src.highlights import _extract_json_array

    assert _extract_json_array('S3 ← [청중 웃음] 를 보면\n```\n[{"a": 1}]\n```') == [{"a": 1}]
    assert _extract_json_array('```json\n[{"b": 2}]\n```') == [{"b": 2}]
    assert _extract_json_array('skip: [] 그리고 [{"c": [1, 2]}]') == [{"c": [1, 2]}]
    assert _extract_json_array('결과 없음 []') == []
    with pytest.raises(ValueError):
        _extract_json_array("한도에 도달했습니다")


def test_praise_reuse_requires_same_titles_and_praise_clips():
    """곡 제목을 바꿔 입력하거나 설교 후보가 있는 영상이면 찬양 빠른 경로가 옛 후보를 재사용하면 안 된다."""
    from src.main import _replace_clips_json, _reusable_praise_clips, _write_praise_key

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        mk = lambda t: Clip(start=1, end=200, title="곡", caption="", hashtags=[], reason="", clip_type=t)
        _replace_clips_json(d, [mk("")])
        assert _reusable_praise_clips(d, "titles:A") is None          # 설교 후보
        _replace_clips_json(d, [mk("praise")])
        assert _reusable_praise_clips(d, "titles:A") is not None      # 기록 없던 옛 찬양 후보는 재사용
        _write_praise_key(d, "titles:A")
        assert _reusable_praise_clips(d, "titles:A") is not None
        assert _reusable_praise_clips(d, "titles:B") is None


def test_naturalize_skips_drops_micro_jumps_and_caps_pieces():
    """2026-11-15 "흐름이 어색하다": '예.' 한마디만 빼는 1초짜리 점프컷은 되살리고, 조각은 4개까지."""
    from src.sermon_cut import _naturalize_skips, kept_runs as _kr

    sents = [Sentence(i, i * 6.0, i * 6.0 + 6.0, f"문장 {i}입니다.") for i in range(14)]
    sents[3] = Sentence(3, 18.0, 19.0, "예.")
    sents[4] = Sentence(4, 19.0, 24.0, "문장 4입니다.")
    log: list[str] = []
    out = _naturalize_skips([(3, 3), (6, 7)], sents, 0, 13, 9, 200.0, log)
    assert out == [(6, 7)]  # 1초짜리는 되살리고 12초짜리 덩어리는 유지
    log = []
    out = _naturalize_skips([(1, 1), (3, 3), (5, 5), (7, 7), (11, 11)], sents, 0, 13, 9, 200.0, log)
    assert len(_kr(0, 13, out)) <= 4


def test_align_end_to_payoff_cuts_at_selected_last_sentence():
    """2026-11-15: 자동자막 끝 시각이 다음 문장 위로 늘어져 끝에 '어떤 환경에 있든지 … 하나님이'가 붙던 문제.
    선정이 고른 마지막 문장의 글자를 정밀 단어에서 찾아 거기서 끊는다(어미가 조금 달라도)."""
    from src.main import align_end_to_payoff

    ws = [Word(745.64, 746.14, "그러니까"), Word(746.14, 747.10, "환경에"), Word(747.10, 747.66, "감사가"),
          Word(747.66, 748.04, "아니라는"), Word(748.04, 748.34, "거예요."), Word(748.50, 749.76, "어떤"),
          Word(749.76, 750.40, "환경에"), Word(750.40, 750.94, "있든지"), Word(753.06, 754.80, "하나님이")]
    seg = Segment(start=745.64, end=754.8, text="", words=ws)
    from types import SimpleNamespace

    clip = SimpleNamespace(start=696.7, end=754.4, keep_ranges=[], payoff_line="그러니까 환경에 감사가 아니라는 거야.")
    e = align_end_to_payoff(clip, [seg])
    assert e is not None and 748.3 <= e <= 748.6
    clip.payoff_line = "전혀 다른 문장으로 끝납니다."
    assert align_end_to_payoff(clip, [seg]) is None


def test_merge_orphan_lines_does_not_cross_sentence_end():
    """2026-11-15: 화면용 텍스트(마침표 뗌)로 경계를 봐서 '많아요. / 기도하는 대로 다 되면'을 섞던 버그."""
    from src.captions import CaptionLine, merge_orphan_lines

    a = [Word(0.0, 0.5, "많아요.")]
    b = [Word(1.0, 1.3, "기도하는"), Word(1.3, 1.6, "대로"), Word(1.6, 1.8, "다"), Word(1.8, 2.1, "되면")]
    out = merge_orphan_lines([CaptionLine(0.0, 0.5, a), CaptionLine(1.0, 2.1, b)], 11.6)
    assert [w.text for w in out[0].words] == ["많아요."]


def test_precise_windows_only_cover_kept_pieces():
    """점프컷 클립은 남기는 조각만 정밀 받아쓰기 한다(449초 통째 → 조각 합계)."""
    from types import SimpleNamespace
    from src.main import precise_windows, segments_in_windows, _precise_worst_hole
    from src.transcribe import Segment, Word

    whole = SimpleNamespace(start=100.0, end=160.0, keep_ranges=[[100.0, 160.0]], teaser_range=None)
    assert precise_windows(whole) == [(96.0, 176.0)]

    jump = SimpleNamespace(
        start=676.0, end=1126.0,
        keep_ranges=[[676.0, 681.0], [1067.0, 1082.0], [1113.0, 1126.0]],
        teaser_range=[1077.8, 1082.1],
    )
    wins = precise_windows(jump)
    assert wins == [(672.0, 685.0), (1063.0, 1142.0)]
    assert sum(b - a for a, b in wins) < 100

    def seg(ts):
        ws = [Word(start=t, end=t + 0.3, text="말") for t in ts]
        return Segment(start=ws[0].start, end=ws[-1].end, text="말", words=ws)

    base = [seg([677.0, 679.0]), seg([700.0 + i * 2 for i in range(150)]), seg([1068.0, 1075.0, 1115.0, 1120.0])]
    precise = [seg([677.1, 679.1]), seg([1068.1, 1075.1, 1115.1, 1120.1])]
    # 들어낸 구간(700~1000초)은 구멍이 아니다
    assert _precise_worst_hole(segments_in_windows(base, wins), precise, jump.start, jump.end) < 5.0
    assert _precise_worst_hole(base, precise, jump.start, jump.end) >= 5.0


def test_start_snap_does_not_pull_back_across_untranscribed_gap():
    """whisper가 낭독 유도 멘트를 못 받아쓰고 '첫째는 하나님의(3.5초로 늘어남) 약속을'로 뭉쳐도
    선정한 시작(676초)을 672초로 되돌리지 않고, 늘어난 단어는 자동자막 시각으로 바로잡는다."""
    from types import SimpleNamespace
    from src.main import _snap_clip_start_to_sentence, retime_stretched_words
    from src.transcribe import Segment, Word

    def seg(items):
        ws = [Word(start=a, end=b, text=t) for a, b, t in items]
        return Segment(start=ws[0].start, end=ws[-1].end, text=" ".join(w.text for w in ws), words=ws)

    precise = [seg([(672.5, 673.56, "첫째는"), (673.56, 677.04, "하나님의"), (677.04, 678.28, "약속을"),
                    (678.28, 679.3, "믿어야"), (679.3, 680.0, "합니다.")])]
    base = [seg([(673.0, 674.0, "첫째는"), (674.0, 676.5, "읽어"), (676.5, 679.0, ">> 하나님의"), (677.8, 679.7, ">> 약속을")])]
    clip = SimpleNamespace(start=676.0, end=1126.0)
    assert retime_stretched_words(precise, base) == 1
    assert abs(precise[0].words[1].start - 676.5) < 0.01
    assert _snap_clip_start_to_sentence(clip, precise) == 676.0
    # 공백 없는 보통 문장은 예전처럼 문장 시작으로 당긴다
    normal = [seg([(100.0, 100.5, "그런데"), (100.5, 101.0, "여러분"), (101.0, 101.6, "보세요.")])]
    assert abs(_snap_clip_start_to_sentence(SimpleNamespace(start=100.8, end=140.0), normal) - 99.95) < 0.01


# ───────────────────────── 컷 타이밍 (2026-12-29 "끊는 타이밍이 어색") ─────────────────────────

def test_combine_keep_snaps_to_frame_grid():
    """이음새 경계는 프레임 격자에 맞춘다 — 영상(프레임 단위)과 소리(샘플 단위)가 조각마다 같은 길이여야
    이음새가 많은 클립(점프컷+쉼 조이기)에서 입 모양과 소리가 벌어지지 않는다(합성 실측: 이음새 7곳에 40ms)."""
    out = _combine_keep(130.0, 10.0, [[10.137, 17.613], [23.351, 31.079]], None, fps=30.0)
    for s, e in out:
        assert abs(s * 30 - round(s * 30)) < 1e-3 and abs(e * 30 - round(e * 30)) < 1e-3
    assert abs(out[0][1] - out[0][0] - 7.4667) < 0.02
    # 전체 한 조각이면 여전히 None(빠른 경로), fps 없이 부르면 예전 0.01초 격자
    assert _combine_keep(30.0, 100.0, [[100.0, 130.0]], None, fps=30.0) is None
    assert _combine_keep(30.0, 100.0, [[105.0, 115.0], [120.0, 125.0]], None) == [(5.0, 15.0), (20.0, 25.0)]


def test_audio_keep_filter_fades_only_at_seams():
    """소리는 조각마다 atrim으로 자르고 이음새에 닿는 가장자리만 아주 짧게 페이드한다(그대로 맞붙이면 '틱').
    클립 맨 앞·맨 끝 가장자리는 여기서 건드리지 않는다."""
    from src.render import _audio_keep_filter, _video_select_expr

    f = _audio_keep_filter([(0.0, 5.0), (8.0, 12.0), (20.0, 26.0)])
    chains = f.split(";")
    assert chains[0] == "asplit=3[ks0][ks1][ks2]" and chains[-1].endswith("concat=n=3:v=0:a=1")
    assert "afade=t=in" not in chains[1] and "afade=t=out" in chains[1]      # 첫 조각: 끝만
    assert "afade=t=in" in chains[2] and "afade=t=out" in chains[2]          # 가운데: 양쪽
    assert "afade=t=in" in chains[3] and "afade=t=out" not in chains[3]      # 마지막 조각: 앞만
    assert _audio_keep_filter([(1.0, 5.0)]) == "atrim=start=1.00000:end=5.00000,asetpts=PTS-STARTPTS"
    # 영상은 반열린 구간(between은 양끝 포함이라 조각마다 한 프레임씩 더 뽑는다)
    assert _video_select_expr([(0.0, 5.0), (8.0, 12.0)]) == "gte(t,0.00000)*lt(t,5.00000)+gte(t,8.00000)*lt(t,12.00000)"


def test_end_fade_does_not_cover_last_word():
    """끝 페이드는 마지막 말이 끝난 뒤의 여유에만 건다. 예전엔 무조건 0.6초라 '…몰라.'의 말끝이 사그라들었다."""
    from src.render import end_fade_sec, speech_tail_sec
    from src.transcribe import Segment, Word

    ws = [Word(start=100.0, end=100.6, text="난"), Word(start=100.6, end=101.2, text="너를"),
          Word(start=101.2, end=101.9, text="몰라."), Word(start=102.6, end=103.0, text="그러면")]
    seg = Segment(start=100.0, end=103.0, text="난 너를 몰라. 그러면", words=ws)
    tail = speech_tail_sec([seg], 90.0, 102.15)          # 마지막 말 끝 101.9 → 여유 0.25초
    assert abs(tail - 0.25) < 1e-6
    assert abs(end_fade_sec(0.6, tail) - 0.25) < 1e-6     # 페이드는 여유만큼만
    assert end_fade_sec(0.6, 0.0) == 0.12                 # 여유가 없으면 틱만 막는다
    assert end_fade_sec(0.6, 2.0) == 0.6                  # 여유가 길면 설정값
    assert end_fade_sec(0.0, 0.3) == 0.0
    # 자동자막처럼 단어 끝이 다음 단어 위로 늘어져 있어도 다음 단어 시작에서 끝난 것으로 본다
    ws2 = [Word(start=100.0, end=104.0, text="몰라."), Word(start=101.0, end=105.0, text="그러면")]
    assert abs(speech_tail_sec([Segment(start=100.0, end=105.0, text="", words=ws2)], 90.0, 101.0) - 0.0) < 1e-6
    assert speech_tail_sec([], 0.0, 10.0) is None


def test_quiet_point_moves_only_to_clear_gaps():
    """소리 틈 스냅: 말 위에 놓인 경계만 가까운 틈으로 옮기고, 이미 틈이거나 틈이 없으면 그대로 둔다."""
    import numpy as np
    from src.cut_snap import HOP_SEC, WIN_SEC, quiet_point

    def level(spans, total=4.0):   # spans 안은 말(-20dB), 밖은 조용(-60dB)
        n = int(total / HOP_SEC)
        lv = np.full(n, -60.0, dtype=np.float32)
        for a, b in spans:
            lv[int((a - WIN_SEC / 2) / HOP_SEC): int((b - WIN_SEC / 2) / HOP_SEC)] = -20.0
        return lv

    lv = level([(1.0, 1.6), (1.75, 2.4), (2.4, 3.0)])
    # 시작이 말머리를 0.04초 먹음 → 직전 틈(1.60~1.75)의 끝 쪽으로
    t = quiet_point(lv, 1.79, 0.12, 0.05, True)
    assert 1.69 <= t <= 1.75
    # 끝이 말끝보다 0.08초 이름 → 말끝 직후로
    t = quiet_point(lv, 2.92, 0.05, 0.12, False)
    assert 3.0 <= t <= 3.06
    # 이미 틈에 서 있으면 그대로(다시 구워도 값이 흘러가지 않는다)
    assert quiet_point(lv, 1.68, 0.12, 0.05, True) == 1.68
    # 틈 없이 붙은 말 사이(2.40)는 옮길 곳이 없다
    assert quiet_point(lv, 2.40, 0.05, 0.05, True) == 2.40
    # 낱말 속 파열음 막힘(40ms)은 틈이 아니다
    lv2 = level([(1.0, 1.50), (1.54, 2.0)])
    assert quiet_point(lv2, 1.47, 0.05, 0.12, False) == 1.47


def test_rhetorical_question_is_a_landing_not_an_open_end():
    """2026-12-29 실측(nOUez83I-qY 둘째 편): 모델이 펀치로 찍은 "은혜로 사는 거 아니에요?" 뒤에 '질문으로 끝났으니
    미완'이라며 "그러나 여전히 사람들은 … 자기 뜻을 따라서 산답니다."를 붙여 끝이 김빠졌다. 답을 품은 수사 의문문은
    그 자체가 착지다. 진짜 질문("이거 아십니까?")은 여전히 답까지 늘린다."""
    from src.sermon_cut import _enum_fix_seams, _enum_trim_tail, _is_rhetorical_question

    for t in ("은혜로 사는 거 아니에요?", "그래도 마음이 지켜지던가요?", "우리가 계획해서 온 자가 어디 있습니까?",
              "하나님이 오게 하신 거 아니야?", "청년 같은 노년이 있다고 하지 않습니까?"):
        assert _is_rhetorical_question(t), t
    for t in ("여러분 이거 아십니까?", "예수님이 뭐라고 하셨을까요?", "은혜로 사는 것입니다."):
        assert not _is_rhetorical_question(t), t

    sents = [
        S(0, 0.0, 6.0, "하나님의 말씀을 따라가야 한계를 넘을 수 있습니다."),
        S(1, 6.0, 12.0, "우리가 세상에 뜻이 있어서 왔습니까?"),
        S(2, 12.0, 18.0, "하나님이 계획이 계셨던 것이고 보내신 이가 하나님이십니다."),
        S(3, 18.0, 24.0, "눈을 뜨니까 오는 거 아니야?"),
        S(4, 24.0, 30.0, "은혜로 사는 거 아니에요?"),
        S(5, 30.0, 38.0, "그러나 여전히 사람들은 육신의 생각과 자기 뜻을 따라서 산답니다."),
        S(6, 38.0, 44.0, "산답니다."),
    ]
    # 일반 컷: 모델이 끝으로 고른 수사 의문문에서 끝난다
    cut, log = verify_and_fix({"core": 2, "start": 0, "end": 4}, sents, 15.0, 60.0, 90.0)
    assert cut is not None and cut["end"] == 4, log
    # 나열 컷: 펀치로 찍힌 수사 의문문 뒤로 늘리지 않고, 뒤에 붙은 부연은 걷어낸다
    keep = _enum_fix_seams(set(range(0, 5)), [0], sents, 0, 6, [], punches={4})
    assert max(keep) == 4
    assert max(_enum_trim_tail(set(range(0, 6)), [0], {4}, sents, [])) == 4
    # 진짜 질문으로 끝나면 예전처럼 답까지 늘린다
    sents2 = sents[:3] + [S(3, 18.0, 24.0, "그러면 누가 보내셨습니까?"), S(4, 24.0, 30.0, "하나님이 보내셨습니다.")]
    cut2, log2 = verify_and_fix({"core": 2, "start": 0, "end": 3}, sents2, 15.0, 60.0, 90.0)
    assert cut2 is not None and cut2["end"] == 4, log2


def test_enum_rival_kept_only_when_clearly_better():
    """2026-12-29 실측(nOUez83I-qY): 그 설교에서 가장 공감 큰 연속 컷(재실행 74점)이 같은 대목을 쓴 58점짜리 '첫째'
    나열 컷 때문에 **채점도 받기 전에** 버려졌다. 이제 같이 채점해 분명히 높을 때만 남긴다(나열 컷은 항상 남는다)."""
    from src.sermon_cut import ENUM_RIVAL_MARGIN, enum_rival_drops

    scores = [58, 35, 74, 36, 61]            # 0·1 = 나열 컷, 2~4 = 일반 컷
    rival = {2: 0, 3: 1, 4: 1}                # 일반 컷 자리 → 겹치는 나열 컷 자리
    assert enum_rival_drops(scores, rival) == {3}          # 74>58, 61>35는 남고 36(35+5 미만)은 빠진다
    assert enum_rival_drops([50, 50 + ENUM_RIVAL_MARGIN - 1], {1: 0}) == {1}
    assert enum_rival_drops([50, 50 + ENUM_RIVAL_MARGIN], {1: 0}) == set()
    assert enum_rival_drops(scores, {}) == set()


def test_cold_open_variant_for_regular_cuts():
    """2026-12-29 "원본이 재미없어도 재밌게": 센 한마디가 설정 뒤에 나오는 일반 컷은 그 한마디를 맨 앞에 미리 트는
    후보를 만든다. 그 자체로 훅(질문·고백·말 걸기·반전)일 때만, 끝 문장(착지)은 미리 틀지 않고, 이미 앞쪽에
    있으면 만들지 않는다. 채택은 채점이 한다 — 훅 +2·이해도 유지·총점 +3."""
    from src.sermon_cut import cold_open_variant, cold_open_wins, score_text

    sents = [
        S(0, 0.0, 6.0, "17년 전입니다."),
        S(1, 6.0, 14.0, "우리 교회가 땅을 사 놓고 건축을 하려고 기도를 하고 있었습니다."),
        S(2, 14.0, 20.0, "회의를 하는데 어떤 분이 손을 들고 말했습니다."),
        S(3, 20.0, 25.0, "저도 하나님의 뜻인지 아닌지 잘 모를 때가 많아요."),
        S(4, 25.0, 33.0, "기도하면 하나님이 보여 주시고 그래서 순종할 때가 많습니다."),
    ]
    cut = {"core": 3, "start": 0, "end": 4, "skip": []}
    v = cold_open_variant(cut, sents, 90.0)
    assert v is not None and v["teaser"] == [3, 3]
    assert score_text(v, sents).startswith("【맨 앞 미리보기】 저도 하나님의 뜻인지")
    assert "▶ 17년 전입니다." in score_text(v, sents)
    assert score_text(cut, sents).startswith("17년 전입니다.")
    # 핵심 한마디가 이미 앞쪽(8초 안)에 있으면 미리 틀 이유가 없다
    assert cold_open_variant({"core": 1, "start": 0, "end": 4, "skip": []}, sents, 90.0) is None
    # 끝 문장(착지)은 미리 틀지 않는다 / 나열 컷·이미 티저가 있는 컷은 건드리지 않는다 / 길이 상한
    assert cold_open_variant({"core": 4, "start": 0, "end": 4, "skip": []}, sents, 90.0) is None
    assert cold_open_variant({**cut, "enum": True}, sents, 90.0) is None
    assert cold_open_variant({**cut, "teaser": [3, 3]}, sents, 90.0) is None
    assert cold_open_variant(cut, sents, 35.0) is None
    # 훅이 아닌 서술문은 후보가 안 된다
    plain = sents[:3] + [S(3, 20.0, 25.0, "하나님은 그 땅을 교회에 주셨습니다."), sents[4]]
    assert cold_open_variant(cut, plain, 90.0) is None

    base = {"core_score": 6, "hook": 3, "retention": 5, "emotion": 5, "relatability": 5, "payoff": 5,
            "quotability": 5, "followable": 7}
    assert cold_open_wins(base, {**base, "hook": 6})                      # 훅 +3, 이해도 유지
    assert not cold_open_wins(base, {**base, "hook": 4})                  # 훅 +1뿐
    assert not cold_open_wins(base, {**base, "hook": 6, "followable": 6})  # 이해도가 떨어지면 안 된다
    base5 = {**base, "hook": 5}
    assert not cold_open_wins(base5, {**base5, "hook": 7, "retention": 2})  # 훅은 올랐지만 총점이 안 오름


def test_title_signals_follow_10k_likes_study():
    """2026-12-29 실측: 좋아요 1만+ 말씀 쇼츠 125개 vs 같은 채널 저조작 1,720개. 상황 호명·방법·기도·감정어·강조어·
    사람 유형·되받아치기는 승자, 설교 제목식 명사구·탐구 질문·부제·20자 초과는 패자다. 예전 점수는 물음표와
    '~마세요'를 통째로 감점해 실제 1만+ 제목("기도가 안될 땐 하지 마세요", "~있나요?")을 깎았다."""
    from src.highlights import build_title_prompt, title_signal_groups, title_signal_score

    # 실제 좋아요 1만+ 제목은 양수
    for t in ("복수하고 싶은 사람이 있을 때", "기도가 안될 땐 하지 마세요", "눈을 뜨고 기도하는 성도",
              "남들이 상처를 줘도 끄떡없는 방법", "보기만 해도 화나는 사람이 있나요?", "늘 불안한 사람에게",
              "'하나님의 일'한다고요? 착각하지 마세요!"):
        assert title_signal_score(t) >= 1, t
    # 실제 저조작 결(설교 제목식 명사구·탐구 질문·부제)은 0 이하
    for t in ("삶으로 증명하는 믿음", "하늘의 권능은 언제 임하는가", "본향을 향한 신앙인의 자세",
              "예수님은 누구에게 능력을 주시는가?", "벼랑 끝 신앙: 하나님이 당신을 극한으로 이끄는 이유"):
        assert title_signal_score(t) <= 0, t
    # 한 그룹 안에서 낱말이 여러 개 걸려도 1점(감정어 둘 = 1) — 신호를 '쌓은' 긴 제목이 이기지 않게
    assert title_signal_groups("두렵고 불안하고 걱정될 때") == ["상황 호명", "감정·고통어"]
    # 직접 묻기·통념을 뒤집는 금지는 감점이 아니다 / 탐구 질문은 감점
    assert title_signal_score("돈 많이 벌게 해달라고 기도하나요?") >= 2
    assert title_signal_score("왜 기도해도 응답이 없을까?") < title_signal_score("기도해도 응답이 없을 때")
    # 20자 초과는 감점
    assert title_signal_score("하나님 뜻이 도무지 긴가민가할 때 확실하게 알 수 있는 방법") < title_signal_score(
        "하나님 뜻이 긴가민가할 때 아는 방법")

    p = build_title_prompt([{"index": 0, "excerpt": "대사"}])
    for must in ("좋아요", "상황 호명", "방법·법 약속", "사람 유형 지목", "되받아치기", "설교 제목식 명사구", "꼬리를 클립마다 바꿔라"):
        assert must in p, must


def test_titles_learn_full_10k_list_and_do_not_pile_on_one_ending():
    """2026-12-29 "그거를 우리거에도 학습해서 그런 식으로 만들어": 좋아요 1만+ 제목 전체를 제목 단계가 통째로 읽는다.
    그러자 모델이 23개 중 19개를 '~때/~다면'으로 뽑았다 — 한 설교의 제목이 한 꼴로 몰리지 않게 코드가 고른다.
    본보기 제목을 그대로 옮긴 것은 그 클립의 제목이 아니므로 버린다."""
    from src.highlights import (_BENCH_KEYS, _title_key, balance_title_tails, build_title_prompt, title_signal_score,
                                title_tail)
    from src.title_benchmark import LIKES_10K_TITLES

    assert len(LIKES_10K_TITLES) >= 100 and all(k >= 10 for k, _ in LIKES_10K_TITLES)
    p = build_title_prompt([{"index": 0, "excerpt": "대사"}])
    assert all(t in p for _, t in LIKES_10K_TITLES)          # 전부 읽힌다
    assert _title_key("복수하고 싶은 사람이 있을 때!") in _BENCH_KEYS  # 그대로 옮긴 것은 걸러진다
    assert _title_key("끼어드는 차에 욱하는 사람에게") not in _BENCH_KEYS

    assert [title_tail(t) for t in ("복수하고 싶은 사람이 있을 때", "교회에 불만이 있다면", "늘 불안한 사람에게",
                                    "끄떡없는 방법", "막막한 강을 건너는 법", "자꾸 읽으라는 이유", "먼저인 것",
                                    "눈을 뜨고 기도하는 성도", "가장 많이 하는 착각", "반드시 해야 하는 기도",
                                    "화나는 사람이 있나요?", "자존감은 여기에서 나옵니다", "삶으로 증명하는 믿음")] == [
        "상황", "상황", "상황", "방법", "방법", "이유", "것", "사람", "착각", "기도", "질문", "말", "명사"]

    # 클립 5개가 전부 '~때'를 1등으로 냈다 — 상한(5개면 2개)까지만 두고, 나머지는 다른 꼴 후보로 바꾼다
    pools = [
        ["후회가 밀려올 때", "후회를 감사로 바꾸는 방법"],
        ["나이가 걸림돌 같을 때", "나이 앞에서 하는 기도"],
        ["시험 전날 막막할 때", "시험 전날 본당에 앉은 성도"],
        ["하나님 뜻을 모를 때", "하나님 뜻을 몰라도 가는 법"],
        ["비가 지겨울 때"],                                    # 바꿀 후보가 없으면 그대로 둔다
    ]
    out = balance_title_tails(pools)
    assert out[:2] == ["후회가 밀려올 때", "나이가 걸림돌 같을 때"]
    assert out[2] == "시험 전날 본당에 앉은 성도" and out[3] == "하나님 뜻을 몰라도 가는 법"
    assert out[4] == "비가 지겨울 때"
    # 몰리지 않았으면 손대지 않는다
    assert balance_title_tails([["a일 때", "b하는 방법"], ["c하는 방법", "d일 때"]]) == ["a일 때", "c하는 방법"]
    # 남의 나이·연도 같은 숫자는 약속이 아니다 — '몇 가지'만 센다
    assert title_signal_score("86세 노인의 고백") == 0 and title_signal_score("기억할 3가지") == 1
