"""클립 구간에 대한 ASS 자막 생성 (카라오케 단어 강조 지원)

짧은 구 단위(max_words_per_line)로 줄바꿈하고, 플랫폼 UI(좋아요/팔로우 버튼 등)에
가리지 않도록 안전 영역(safe_area) 안에 배치한다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.transcribe import Segment, Word


@dataclass
class CaptionLine:
    start: float   # 클립 시작 기준 상대 시간(초)
    end: float
    words: list[Word]  # 원본(절대 시간) 단어 타임스탬프 그대로 보관


# 비언어 표기 토큰: [한숨] [콧방귀] [웃음] [박수] [음악] (웃음) ♪ 등.
# 전사기(유튜브 자동자막·whisper)가 소리 묘사를 이렇게 끼워 넣는데, 이건 '들리는 말'이 아니라
# 자막에 그대로 구워지면 안 된다(2026-09-23 신고). 대괄호는 한국어 설교 대사에 쓸 일이 없어
# 내용을 가리지 않고 통째로 걷어낸다. 소괄호는 뜻 있는 말에도 쓰이므로 '알려진 소리 묘사'만 뺀다.
_MULTISPACE = re.compile(r"\s{2,}")
_NONSPEECH_BRACKET = re.compile(r"\[[^\]]*\]")
_NONSPEECH_PAREN = re.compile(
    r"\((?:한숨|콧방귀|웃음|웃음소리|박수|박수 ?소리|음악|노래|기침|헛기침|침묵|환호|울음|흐느낌)\)"
)


def _clean_word_text(text: str) -> str:
    """유튜브 자동자막의 화자 표시(>>)·비언어 표기([한숨]·[웃음]…)를 자막에서 걷어낸다.
    (정밀 재전사 실패로 원본 자동자막으로 폴백할 때 '>> 우리의…'처럼 노출되던 문제 방지.)
    토큰 전체가 비언어 표기면 빈 문자열이 되어 호출부에서 그 단어 자체가 버려진다."""
    t = text.strip()
    while t.startswith(">"):
        t = t[1:].strip()
    t = t.replace("♪", " ").replace("♫", " ")  # ♪ ♫
    t = _NONSPEECH_BRACKET.sub(" ", t)
    t = _NONSPEECH_PAREN.sub(" ", t)
    t = _MULTISPACE.sub(" ", t).strip()
    # 표기만 빼고 남은 문장부호 쪼가리("," ".")는 자막에서 의미가 없다.
    if t and not any(ch.isalnum() for ch in t):
        return ""
    return t


# 뜻 없이 끼어드는 순수 간투사/추임새. 이것들만 자막에서 걷어낸다. 뜻을 가진 지시어
# ('그 나라'의 '그', '이제'='now' 등)와 혼동될 수 있는 단어는 부작용이 커서 넣지 않는다
# (그런 공격적 제거는 aggressive_filler 옵션에서만).
_FILLER_WORDS = {"음", "어", "에", "으", "엄", "아", "응", "어어", "으음", "음음", "아아", "어으",
                  "예"}  # 설교 말버릇으로 자주 끼는 추임새 "예~"(대답의 "예"와 겹치지만 사용자 요청)
# 공격적 모드에서 추가로 제거할, 자주 군더더기지만 가끔 뜻을 갖는 단어들.
_FILLER_WORDS_AGGRESSIVE = _FILLER_WORDS | {"그", "그그", "인제", "막", "뭐", "저", "저기"}


# 추임새 음절만으로 된 토큰("어어어", "으음", "음~", "에에", "허")도 전부 추임새다 — 사전에 없는 변형이
# 새던 것(2026-09-29 "응. 어 이런 의성어가 자막에 들어간다"). '예/네'는 대답으로도 쓰이므로 사전(_FILLER_WORDS)의
# 판단을 따르고 여기엔 넣지 않는다.
_FILLER_SYLLABLE_RE = re.compile(r"^[음어에으엄아응흠허]{1,4}$")
_FILLER_TRAIL = ".,!?…·~"


def _is_filler(text: str, aggressive: bool = False) -> bool:
    """단어가 순수 추임새인지 — 앞뒤 문장부호·물결은 떼고 판단한다."""
    t = text.strip().strip(_FILLER_TRAIL).strip()
    if not t:
        return False
    if _FILLER_SYLLABLE_RE.match(t):
        return True
    return t in (_FILLER_WORDS_AGGRESSIVE if aggressive else _FILLER_WORDS)


# 공격적 모드에서도 '그' 뒤에 이 말이 오면 지시어(그 외에·그 때·그 사람)라 남긴다 — 지우면 뜻이
# 깨진다(실측 2026-10-29: "그 외에 많은 것을" → "외에 많은 것을").
_DEMONSTRATIVE_NEXT = ("외", "때", "사람", "날", "후", "뒤", "다음", "동안", "자리", "이후", "이전", "당시", "순간")


def _filler_mask(toks: list[str], aggressive: bool) -> list[bool]:
    """토큰별 추임새 여부. 공격적 모드의 '그'는 다음 토큰을 보고 지시어면 남긴다."""
    out = []
    for i, t in enumerate(toks):
        f = _is_filler(t, aggressive)
        if f and aggressive and t.strip().strip(_FILLER_TRAIL) == "그" and i + 1 < len(toks):
            nxt = toks[i + 1].strip()
            if nxt.startswith(_DEMONSTRATIVE_NEXT):
                f = False
        out.append(f)
    return out


def strip_filler_tokens_text(text: str, aggressive: bool = False) -> str:
    """줄 텍스트(편집기 저장본·교정 결과처럼 단어 시각이 없는 문자열)에서 추임새 토큰을 걷어낸다.
    단어 단위 경로(_collect_words_in_range)와 같은 판단을 줄 단위에도 적용해, 저장된 자막에 박힌
    "응. 어"도 렌더·편집기 양쪽에서 사라지게 한다. 전부 추임새면 빈 문자열."""
    toks = (text or "").split()
    return " ".join(t for t, f in zip(toks, _filler_mask(toks, aggressive)) if not f).strip()


def _collect_words_in_range(
    segments: list[Segment], clip_start: float, clip_end: float,
    strip_filler: bool = True, aggressive_filler: bool = False,
) -> list[Word]:
    words: list[Word] = []
    for seg in segments:
        if seg.end < clip_start or seg.start > clip_end:
            continue
        for w in seg.words:
            # 완전 포함(start>=clip_start and end<=clip_end)으로 거르면 클립 경계에 걸친
            # 첫/끝 단어가 자막에서 통째로 빠져 "첫 마디부터 자막이 안 맞는" 체감 싱크 문제가
            # 생긴다. 단어 중간점이 클립 안이면 포함시키고, 시간만 클립 경계로 클램프한다.
            mid = (w.start + w.end) / 2.0
            if clip_start <= mid <= clip_end:
                cleaned = _clean_word_text(w.text)
                if cleaned:
                    ws = max(w.start, clip_start)
                    we = min(w.end, clip_end)
                    words.append(Word(start=ws, end=max(we, ws + 0.05), text=cleaned))
    # 유튜브 자동자막은 '롤링' 방식이라 연속 자막 이벤트가 같은 단어를 겹쳐서 반복한다.
    # 그대로 두면 자막이 겹쳐 2줄로 뜨고 싱크가 어긋난다. 시간 순 정렬 후 같은 단어가
    # 겹치거나 거의 같은 시각에 중복되면 하나만 남긴다.
    words.sort(key=lambda w: (w.start, w.end))
    deduped: list[Word] = []
    for w in words:
        # 롤링 중복만 제거: 같은 단어가 거의 같은 시각에 다시 나온 경우에만 버린다.
        # (단어 end 시간 비교로 거르면 롤링 자막의 긴 end 때문에 뒤 단어가 줄줄이 삭제되어
        #  자막이 반토막 나는 문제가 있었음 — start 근접만 본다.)
        if any(d.text == w.text and abs(d.start - w.start) < 0.25 for d in deduped[-3:]):
            continue
        deduped.append(w)
    # 뜻 없는 추임새(음·어·에…) 제거. 자막은 전사 기록이 아니라 읽기 보조물이라, 군더더기를
    # 걷어내면 훨씬 정갈하다. 오디오는 그대로라 남은 단어들의 카라오케 타이밍은 영향 없다.
    if strip_filler:
        mask = _filler_mask([w.text for w in deduped], aggressive_filler)
        deduped = [w for w, f in zip(deduped, mask) if not f]
    return deduped


def _distribute_by_chars(toks: list[str], a: float, b: float) -> list["Word"]:
    """[a, b] 구간을 토큰들의 글자 수에 비례해 나눠 Word 리스트로 만든다(카라오케 강조용).
    균등 분배보다 자연스럽다 — 긴 단어가 더 오래 강조된다."""
    weights = [max(1, len(t)) for t in toks]
    total_w = sum(weights) or 1
    span = max(0.1, b - a)
    out: list[Word] = []
    cur = a
    for t, wt in zip(toks, weights):
        dur = span * wt / total_w
        out.append(Word(start=cur, end=cur + dur, text=t))
        cur += dur
    return out


def _lines_from_overrides(
    caption_overrides: list, clip_start: float
) -> list[CaptionLine]:
    """사용자가 편집기에서 확정한 자막 라인({start,end,text} 절대초)을 화면용 라인으로 변환한다.

    원칙: **편집기에 보이는 시간이 곧 영상에 구워지는 시간**(WYSIWYG). 각 줄은 사용자가
    선언한 [start, end]를 그대로 쓰고, 줄 안의 카라오케(\\k)는 글자 수 비례로 나눈다.

    예전엔 참조 전사(clip_words)에서 '실제 발화 리듬'을 빌려오는 3단계 로직이 있었지만
    전면 제거했다(2026-09-03) — 참조 시각은 편집기에 보이는 시간과 미묘하게 달라서
    (무음 보정 유무·롤링 겹침·압축 보정), 저장할 때마다 싱크가 흔들리고 단어가 유실되는
    사고가 연쇄로 났다("수정할수록 싱크가 깨진다" 신고의 구조적 원인). 이제 편집기 초안
    자체가 정밀 인식 시각에서 나오므로(web_app._caption_lines_for_clip), 선언된 줄 시간이
    이미 정확하고, 시간을 다시 맞추고 싶으면 '싱크 맞추기' 버튼(명시적 동작)을 쓴다.
이제는 편집기가 확정한 시간을 그대로 쓴다."""
    lines: list[CaptionLine] = []
    for ov in caption_overrides:
        # 비언어 표기에 이어 추임새 토큰("응." "어")도 걷어낸다 — 저장본에 박혀 있어도 영상엔 안 나가게.
        text = strip_filler_tokens_text(_clean_word_text(str(ov.get("text", ""))))
        if not text:
            continue
        rel_start = float(ov["start"]) - clip_start
        rel_end = max(rel_start + 0.05, float(ov["end"]) - clip_start)
        lines.append(CaptionLine(
            start=rel_start, end=rel_end,
            words=_distribute_by_chars(text.split(), rel_start, rel_end),
        ))
    return lines


def _clamp_lines_non_overlap(lines: list[CaptionLine]) -> list[CaptionLine]:
    """자막 라인들의 '표시 구간([start,end])'이 서로 겹치지 않게 정리한다.

    유튜브 자동자막으로 폴백하면 단어 end 타임스탬프가 다음 단어 위로 길게 겹치는
    '롤링' 특성 때문에, 4단어씩 끊은 인접 라인의 표시 구간이 시간상 겹쳐 화면에 자막이
    2줄로 동시에 뜬다. 시작 시간 순으로 정렬한 뒤 각 라인의 end를 다음 라인 start까지만
    보이도록 잘라, 어떤 순간에도 한 줄만 표시되게 한다. 길이가 0 이하가 되는 라인은 버린다.

    라인 end를 자르면 그 안의 단어(\\k 카라오케 타이밍)도 같이 잘라야 한다 — "상대값이라
    영향 없다"는 예전 가정이 틀렸다: caption_overrides가 실제 단어(base_segments)의 원래
    타임스탬프를 그대로 물려받는 경우(실측: 롤링 자막에서 매칭된 단어들의 원래 구간이
    4초인데, 다음 줄과 겹쳐 표시 구간이 0.1초로 잘린 사례), \\k 합계(4초)가 실제 표시
    시간(0.1초)보다 훨씬 길게 남아 강조색이 글자가 사라진 뒤에도 계속 진행 중인 것처럼
    보였다("싱크가 안 맞는다"의 실제 원인). 단어를 라인의 최종 end 안으로 잘라 넣어
    \\k 합계가 항상 실제 표시 시간과 일치하게 만든다."""
    ordered = sorted(lines, key=lambda l: l.start)
    result: list[CaptionLine] = []
    for i, line in enumerate(ordered):
        end = line.end
        if i + 1 < len(ordered):
            end = min(end, ordered[i + 1].start)
        if end - line.start < 0.05:
            continue
        # 단어끼리도 겹치지 않게 순서대로 눌러 담고, 라인의 최종 표시 구간을 넘치면 단어를
        # '버리는' 게 아니라 구간 안으로 선형 압축한다. (예전엔 넘친 단어를 드롭했는데,
        # 인접 라인이 각자 실제 발화 시각을 빌려 쓰면 서로 침범하는 경우가 생겨 마지막
        # 단어가 통째로 사라졌다 — 실측: '안 되잖아요'에서 '되잖아요' 유실. 압축은 리듬이
        # 아주 살짝 빨라질 뿐 내용은 절대 잃지 않는다.)
        words = []
        prev_end = line.start
        for w in line.words:
            ws = max(w.start, prev_end)
            we = max(w.end, ws + 0.03)
            words.append(Word(start=ws, end=we, text=w.text))
            prev_end = we
        if words and words[-1].end > end:
            a = words[0].start
            src_span = max(1e-6, words[-1].end - a)
            scale = max(0.05, end - a) / src_span
            words = [
                Word(start=a + (w.start - a) * scale, end=a + (w.end - a) * scale, text=w.text)
                for w in words
            ]
        result.append(CaptionLine(start=line.start, end=end, words=words))
    return result


def _ends_phrase(text: str) -> bool:
    """단어가 문장/절 끝(문장부호)으로 끝나는지 — 여기서 줄을 끊으면 자연스럽다."""
    t = (text or "").strip()
    return bool(t) and t[-1] in ".?!…"


def _display_text(text: str) -> str:
    """화면에 실제로 보여줄 단어 텍스트. 정밀 전사가 붙이는 끝 마침표는 자막에서 어색해
    떼어낸다(사용자 요청). 물음표/느낌표는 뜻을 가지므로 남긴다. 분절(줄바꿈) 판단은
    마침표를 떼기 전 원본 텍스트로 하므로 여기서 떼도 경계 품질에는 영향이 없다."""
    # ASS 특수문자 무력화: '{…}'는 오버라이드 블록으로 먹혀 글자가 통째로 사라지고, '\N'·'\h'는
    # 줄바꿈·공백으로 바뀐다. 사용자/AI 텍스트에 섞이면 화면에서 깨지므로 같은 모양의 전각 문자로
    # 바꾼다(한글 자막엔 거의 안 나오는 문자라 보이는 차이 없음). 텍스트영역의 \r도 걷어낸다.
    t = (text or "").replace("\r", "").translate(_ASS_SAFE).strip()
    stripped = t.rstrip(".")
    return stripped if stripped else t


_ASS_SAFE = str.maketrans({"{": "｛", "}": "｝", "\\": "＼"})


# ---- 한국어 의미 단위 줄바꿈 규칙 ----------------------------------------
# 이 단어 '뒤'에서 끊으면 어색한 것들: 부정 부사(안/못)는 뒤 용언과 한 몸이고,
# 관형사(그/이/저/한/두…)는 뒤 명사를 꾸민다. 의존명사(수/것/줄…)는 앞뒤 모두와 묶인다.
# (2026-09-21 신고: "의미가 통하는 데까지 끊어야 하는데 이상하게 잘린다" — 실측에서
# '우리 / 교회를', '이런 / 식으로', '굉장히 / 가까우신'처럼 꾸미는 말과 꾸밈받는 말이
# 갈라졌다. 관형사·부사를 대폭 보강했다.)
_NO_BREAK_AFTER = {"안", "못", "잘", "더", "덜", "꼭", "왜", "그", "이", "저", "한", "두", "세", "네",
                   "수", "것", "거", "줄", "때", "뿐", "채", "지",
                   # 관형사·대명사 수식(뒤 명사와 한 몸)
                   "우리", "저희", "그런", "이런", "저런", "어떤", "무슨", "웬", "새", "첫", "매",
                   "각", "온", "온갖", "여러", "모든", "다른", "같은", "옛", "지난", "다음", "본",
                   "몇", "여러분", "그의", "저의", "나의", "내", "네", "제",
                   # 뒤 용언을 꾸미는 부사(끊으면 서술어와 갈라진다)
                   "아주", "매우", "굉장히", "너무", "정말", "진짜", "참", "좀", "조금", "많이",
                   "가장", "제일", "늘", "항상", "자주", "다시", "함께", "서로", "빨리", "천천히",
                   "결국", "드디어", "마침내", "거의", "전혀", "절대", "결코", "반드시", "꼭꼭",
                   "이미", "벌써", "아직", "먼저", "바로", "그냥", "막", "갓", "딱", "훨씬"}
# 이 말들 '앞'에서 끊으면 자연스럽다 — 새 문장·새 절을 여는 접속 부사.
_DEP_NOUNS = {"수", "것", "거", "줄", "때", "뿐", "채", "지"}
_DEP_NOUN_PREDICATES = ("있", "없", "아니", "같", "모르", "몰", "알", "하", "되", "돼", "않", "됩", "합", "했", "됐")
_BREAK_BEFORE_BONUS = ("그래서", "그리고", "그러나", "그런데", "하지만", "그러니까", "그러면",
                       "그러므로", "따라서", "왜냐하면", "그럼", "근데", "또한", "즉", "결국")
# 이 단어 '앞'에서 끊으면 어색한 것들: 의존명사('감당할 수', '가시는 거')와
# 보조용언('되지 않고', '하지 못하고')은 앞 말에 붙어야 뜻이 산다.
_NO_BREAK_BEFORE_EXACT = {"수", "것", "거", "줄", "때", "뿐", "채", "만큼", "중", "등",
                          "수가", "수는", "수도", "수를", "수밖에", "줄로", "줄은", "줄을",
                          "것입니다", "것이다", "것이죠", "것이에요", "겁니다", "거예요", "거죠", "거야",
                          # 의존명사에 조사가 붙은 꼴도 앞말과 한 몸이다('가까우신 / 거로' 방지)
                          "거로", "거를", "거가", "거는", "거도", "거에", "건", "걸", "게",
                          "것을", "것이", "것은", "것도", "것과", "것에", "것까지",
                          "때가", "때는", "때를", "때에", "때도", "뿐만", "채로", "중에", "중에서",
                          "만큼은", "만큼의", "듯이", "듯한", "척", "법", "리가", "따름입니다",
                          # 관형형 뒤 사람 의존명사('보내신 / 분이', '뿌리는 / 자가')
                          "자", "자가", "자는", "자를", "자도", "자의", "자예요", "자입니다",
                          "분", "분이", "분은", "분을", "분도", "분의", "분들", "분들이",
                          # 홑 "이"는 뺐다(2026-11-15): 지시어 '이 노트에는'·'이 송 집사가'가 훨씬 흔한데 의존명사로 오인해
                          # 모델이 잘 나눈 '볼 시간이 없는데 / 이 노트에는'을 '볼 시간이 없는데 이 / 노트에는'으로 망가뜨렸다.
                          "이가", "이는", "이를"}
_NO_BREAK_BEFORE_PREFIX = ("않", "못하", "없")
# 이 어미로 끝나면 절(節)이 일단락된 것 — 여기서 끊으면 자연스럽다.
_CLAUSE_ENDINGS = ("고", "서", "며", "면", "는데", "지만", "니까", "다가", "라서", "려고",
                   "다면", "거든요", "는데요", "어요", "아요")
# 문장 종결 어미 — 최상급 경계.
_SENTENCE_ENDINGS = ("습니다", "합니다", "됩니다", "입니다", "니다", "십시오", "세요", "에요",
                     "예요", "겠죠", "네요", "군요", "잖아요", "이죠", "하죠", "거죠")


def _break_score(words: list[Word], j: int, max_gap: float) -> float:
    """words[j-1]과 words[j] 사이에서 줄을 끊는 것의 자연스러움 점수.
    문장 끝 > 절 끝 > 뚜렷한 쉼 > 무표정 경계 > 조사 뒤 순이며, 부정어/관형사 뒤와
    의존명사·보조용언 앞은 금지(-100)한다."""
    score = _break_score_text(words[j - 1].text, words[j].text)
    if score <= -100.0 or score >= 10.0:
        return score
    gap = words[j].start - words[j - 1].end
    if gap >= max_gap:
        score += 5.0
    elif gap >= 0.25:
        score += 2.0
    return score


def _break_score_text(prev_text: str, next_text: str) -> float:
    """텍스트만으로 보는 줄 끊기 점수(시각 정보 없음). 한 줄이 화면 폭을 넘어 2줄로 내릴 때의 분할점 선택에도 쓴다 —
    예전 분할점은 '두 줄 폭이 가장 고른 곳'만 봐서 "기도하는 대로 다 / 되면 망한다고요?", "감사할 / 수 있는"처럼
    의존명사·부사 사이를 갈랐다(2026-11-06 실신고 "한 번에 뽑으면 줄 넘김이 부자연스러운 게 아직도 안 고쳐짐")."""
    prev = prev_text.strip()
    prev_bare = prev.strip(".,!?…·")
    nxt = next_text.strip()
    nxt_bare = nxt.strip(".,!?…·")
    # 문장이 끝난 지점은 금지 규칙보다 우선한다: '…가시는 거.'처럼 의존명사로 끝나는
    # 문장 뒤에서 못 끊으면 다음 문장('우리는 무지합니다')이 같은 줄에 섞인다(실측).
    if _ends_phrase(prev):
        return 12.0
    if prev_bare.endswith(_SENTENCE_ENDINGS):
        return 10.0
    if prev_bare in _NO_BREAK_AFTER:
        # 의존명사('수·것·거·줄…') 뒤는 서술어가 이어질 때만 금지다('할 수 / 있다', '하는 거 / 아니에요').
        # 뒤에 새 구가 오면('안 되는 거 / 포기한 민법인데') 거기가 오히려 자연스러운 경계인데, 무조건 금지라서 모델이
        # 잘 나눈 줄을 '안 되는 거 포기한 / 민법인데'로 다시 갈랐다(2026-11-15 실측).
        if prev_bare not in _DEP_NOUNS or nxt_bare.startswith(_DEP_NOUN_PREDICATES):
            return -100.0
    if nxt_bare in _NO_BREAK_BEFORE_EXACT or nxt_bare.startswith(_NO_BREAK_BEFORE_PREFIX):
        return -100.0
    score = 0.0
    if prev_bare.endswith(("해야", "돼야", "되야", "어야", "아야", "하여야")):
        score -= 8.0  # '해야 / 할', '믿어야 / 됩니다' — 의무 표현은 뒤 용언과 한 몸
    if nxt_bare in _BREAK_BEFORE_BONUS:
        score += 5.0  # 접속 부사 앞 — 새 호흡이 시작되는 자리
    if prev_bare.endswith(_CLAUSE_ENDINGS):
        score += 6.0
    elif prev_bare.endswith(("을", "를")):
        score -= 2.0  # 목적어와 서술어 사이 — 되도록 붙여둔다
    elif prev_bare.endswith("의"):
        score -= 4.0  # 관형격 조사 뒤는 거의 항상 어색
    return score


def _char_units(ch: str) -> float:
    """글자 하나의 대략적 폭(폰트 크기 1.0 = 전각 1자 기준). 한글/한자는 전각(1.0),
    공백·라틴·숫자·문장부호는 반각 이하. libass 실제 렌더 폭의 근사치로, 자막이
    화면 폭을 넘어 2줄로 자동 랩핑되는지 판단하는 데 쓴다."""
    o = ord(ch)
    if 0xAC00 <= o <= 0xD7A3 or 0x4E00 <= o <= 0x9FFF or ch in "…—":
        return 1.0
    if ch == " ":
        return 0.34
    if ch.isdigit() or "a" <= ch <= "z" or "A" <= ch <= "Z":
        return 0.56
    return 0.45


def _line_units(words: list[Word]) -> float:
    text = " ".join(_display_text(w.text) for w in words)
    return sum(_char_units(c) for c in text)


HARD_LINE_GAP = 1.5  # 이 이상 쉬면 한 줄로 묶지 않는다(chunk_words_into_lines)


def chunk_words_into_lines(
    words: list[Word], max_words_per_line: int, max_gap: float = 0.45,
    max_units: float | None = None,
) -> list[CaptionLine]:
    """자막 줄바꿈을 기계적 N단어 컷이 아니라 말의 의미 경계에서 한다.

    기존 방식(4단어 강제 컷)은 '안 되지 / 않고', '가시는 / 거'처럼 한 뜻 단위를
    두 줄로 찢어 읽기 흐름을 깨뜨렸다(실측 불만). 대신 각 후보 지점의 자연스러움을
    _break_score로 채점해, 창(최대 max_words_per_line, 금지 경계 회피 시 +1단어까지)
    안에서 가장 좋은 지점을 골라 끊는다. 문장부호로 끝나는 단어 뒤 > 연결어미 뒤 >
    뚜렷한 쉼 순으로 선호하고, 부정어·관형사 뒤/의존명사·보조용언 앞은 절대 안 끊는다.

    max_units가 주어지면(화면 폭 ÷ 폰트 크기) 그 폭을 넘는 줄은 금지한다: 자막은
    무조건 화면에 1줄이어야 하고(사용자 요구), 넘치면 libass가 멋대로 2줄로 랩핑하므로
    아예 후보에서 제외해 각 조각이 따로따로 순차 표시되게 한다."""
    lines: list[CaptionLine] = []
    i = 0
    n = len(words)
    while i < n:
        # 후보: 현재 줄을 words[i:j]로 확정하는 j들. 기본 창은 max_words_per_line,
        # 금지 경계를 피해야 할 때를 위해 1단어 초과(오버플로 페널티)까지 본다.
        best_j, best_score = i + 1, -1e9
        # 창을 max_words_per_line(+1)로 묶어두면 3~4단어 안에 '끊어도 되는 자리'가 아예
        # 없을 때 억지로 뜻을 갈라야 했다(2026-09-21 신고). 화면 폭(max_units)이 허락하는
        # 한 몇 단어 더 보되, 초과 단어마다 점수를 깎아 '의미 경계를 사는 값'으로만 쓴다.
        for j in range(i + 1, min(i + max_words_per_line + 3, n) + 1):
            # 화면 폭 초과 줄은 후보 자체가 아니다 (단, 한 단어는 쪼갤 수 없어 허용).
            if max_units is not None and j - i > 1 and _line_units(words[i:j]) > max_units:
                break  # 단어를 더 붙일수록 더 넘치므로 이후 j도 전부 불가
            # 1.5초 넘는 쉼(점프컷으로 들어낸 구간 포함)은 무조건 줄을 끊는다. 금지 경계(-100)가
            # 이걸 이기면 '뭘로 | (잘린 4.5초) | 40여 명의 저자가'가 한 줄로 묶여 줄 시각이 잘린
            # 구간에 걸쳤고, 교정이 '뭘로'를 지우자 줄 전체가 렌더에서 버려졌다(2026-10-27 실신고).
            if j - i > 1 and words[j - 1].start - words[j - 2].end >= HARD_LINE_GAP:
                break
            if j >= n:
                score = 100.0  # 마지막 단어까지 담으면 그대로 끝
            else:
                score = _break_score(words, j, max_gap)
                wlen = j - i
                score += wlen * 0.4          # 같은 값이면 줄을 조금 더 채우는 쪽 선호
                if wlen == 1:
                    score -= 6.0             # 한 단어짜리 깜빡이 줄 억제
                if wlen > max_words_per_line:
                    # 한 단어 초과할 때마다 점점 비싸진다 — 절/문장 끝(+6/+10)이나 금지
                    # 경계 회피(-100)를 얻을 때만 더 길어진다.
                    score -= 2.2 * (wlen - max_words_per_line)
            if score > best_score:
                best_j, best_score = j, score
        cur = words[i:best_j]
        lines.append(CaptionLine(start=cur[0].start, end=cur[-1].end, words=cur))
        i = best_j
    if max_units is not None:
        lines = merge_orphan_lines(lines, max_units)
    return lines


ORPHAN_MAX_UNITS = 4.0  # 이 폭 이하(또는 한 단어)인 줄은 '외톨이' — 화면에 깜빡 떴다 사라져 끊겨 보인다


def merge_orphan_lines(lines: list[CaptionLine], max_units: float) -> list[CaptionLine]:
    """외톨이 줄(한 단어·아주 짧은 줄)을 이웃 줄과 합치거나, 합쳐서 폭을 넘으면 두 줄을 고르게 다시 나눈다.

    왜(2026-11-15 "자막이 너무 끊김, 줄바꿈이 이상해"): 앞에서부터 폭을 채우며 자르면 꼬리가 남는다 —
    '옛날에 나침반이 없던 / 시절에', '무엇을 듣느냐 / 아닙니까?', '그래서 어느 순간 / 딱 걸려'. 사람이 손으로
    고칠 땐 뜻 덩어리를 먼저 잡고 고르게 나누므로 이런 꼬리가 없다. 휴리스틱·모델 줄 묶기 두 경로의 결과에
    똑같이 적용한다(초안 = 렌더).
    규칙: 문장 끝을 넘겨 합치지 않는다 / 1.5초+ 쉼(점프컷)을 넘겨 합치지 않는다 / 금지 경계에서 나누지 않는다 /
    더 나아지지 않으면 그대로 둔다(문장 끝의 짧은 마무리 '만났습니다.'는 허용)."""
    def _u(ws: list[Word]) -> float:
        return _line_units(ws)

    def _orphan(ws: list[Word]) -> bool:
        return len(ws) == 1 or _u(ws) <= ORPHAN_MAX_UNITS

    def _t(w: Word) -> str:
        # 경계 판단은 마침표가 붙은 원문으로 한다. 예전엔 화면용 텍스트(_display_text — 끝 마침표를 뗀다)로 봐서
        # 문장 끝을 못 알아보고 '많아요. / 기도하는 대로 다 되면'을 '많아요 기도하는 / 대로 다 되면'으로 섞었다
        # (2026-11-15 실측: 모델이 잘 나눈 줄을 이 후처리가 망가뜨림).
        return (w.text or "").strip()

    def _sentence_end(w: Word) -> bool:
        return _break_score_text(_t(w), "") >= 10.0

    def _mk(ws: list[Word]) -> CaptionLine:
        return CaptionLine(start=ws[0].start, end=ws[-1].end, words=ws)

    def _resplit(ws: list[Word], old_cut: int) -> list[list[Word]] | None:
        """ws를 두 줄로 다시 나눈다. 원래 분할(old_cut)보다 나은 게 없으면 None."""
        def _key(c: int):
            left, right = ws[:c], ws[c:]
            if _u(left) > max_units or _u(right) > max_units:
                return None
            sc = _break_score_text(_t(ws[c - 1]), _t(ws[c]))
            if sc <= -50.0:
                return None
            orphans = int(_orphan(left)) + int(_orphan(right))
            return (-orphans, min(sc, 6.0), -abs(_u(left) - _u(right)))

        base = _key(old_cut)
        best_c, best_k = None, None
        for c in range(1, len(ws)):
            k = _key(c)
            if k is not None and (best_k is None or k > best_k):
                best_c, best_k = c, k
        if best_c is None or best_c == old_cut or (base is not None and best_k[0] <= base[0]):
            return None  # 외톨이 수가 줄지 않으면 손대지 않는다
        return [ws[:best_c], ws[best_c:]]

    out = list(lines)
    i = 0
    budget = len(out) * 3 + 10
    while i < len(out) and budget > 0:
        budget -= 1
        cur = out[i]
        # 외톨이는 아니어도 폭의 절반이 안 되는 짧은 줄('우리는 또' / '욕심이 있어요')은, 이웃과 합쳐 한 줄에
        # 통째로 들어갈 때만 합친다(다시 나누지는 않는다) — 같은 문장을 두 번 깜빡이게 할 이유가 없다.
        is_orphan = bool(cur.words) and _orphan(cur.words)
        if not cur.words or not (is_orphan or _u(cur.words) <= max_units * 0.5):
            i += 1
            continue
        done = False
        # 앞 줄과 합치기(앞 줄이 문장을 끝내지 않았을 때), 안 되면 뒷줄과(이 줄이 문장을 끝내지 않았을 때)
        for j in (i - 1, i):
            if j < 0 or j + 1 >= len(out):
                continue
            a, b = out[j], out[j + 1]
            if not a.words or not b.words or b.words[0].start - a.words[-1].end >= HARD_LINE_GAP:
                continue
            if _sentence_end(a.words[-1]):
                continue
            ws = a.words + b.words
            if _u(ws) <= max_units:
                out[j:j + 2] = [_mk(ws)]
                i = max(0, j)
                done = True
                break
            parts = _resplit(ws, len(a.words)) if is_orphan else None
            if parts:
                out[j:j + 2] = [_mk(p) for p in parts]
                i = max(0, j)
                done = True
                break
        if not done:
            i += 1
    return out


def _hi_bare(s: str) -> str:
    """하이라이트 매칭용 정규화: 앞뒤 문장부호·공백 제거 + 라틴 소문자화."""
    return (s or "").strip().strip(" .,!?…·\"'()[]{}~-").lower()


def _make_highlight_matcher(keywords: list[str] | None):
    """자막 단어가 강조 대상인지 판정하는 함수를 만든다.

    한국어 자막 단어는 조사가 붙어("사랑을","은혜가") 정식 키워드와 정확히 안 맞을 때가
    많다. 그래서 '키워드가 단어에 포함' 또는 '단어가 키워드에 포함'이면 강조로 본다.
    2글자 미만 키워드는 오탐이 커서 제외한다."""
    bares = [b for b in (_hi_bare(k) for k in (keywords or [])) if len(b) >= 2]
    if not bares:
        return None

    def _match(disp: str) -> bool:
        low = _hi_bare(disp)
        if len(low) < 2:
            return False
        return any(kw in low or low in kw for kw in bares)

    return _match


def _highlight_wrap(disp: str, hi_color: str, style: str = "fill") -> str:
    r"""핵심 단어를 강조로 감싼다. {\r}로 스타일 기본값으로 복귀.

    - "fill"(기본): 글자 자체를 형광색+볼드(우리 기존 강조).
    - "marker": 어두운 글자 + 두꺼운 형광 외곽선 → 인스타 레퍼런스의 '형광펜' 느낌.
      (ASS 외곽선은 글리프를 따라가 사각형 박스는 아니지만 형광 하이라이트로 읽힌다.)"""
    if style == "marker":
        return f"{{\\1c&H00202020&\\3c{hi_color}\\bord10\\b1}}{disp}{{\\r}}"
    return f"{{\\c{hi_color}\\b1}}{disp}{{\\r}}"


def _css_hex_to_ass_color(hex_color: str) -> str:
    """CSS #RRGGBB -> ASS 색(순수, 알파 없음) &HBBGGRR&. 스튜디오 색상 피커가 CSS 표기라
    변환이 필요하다(ASS는 BGR 순서 + 알파 반전이라 그대로 못 쓴다)."""
    h = (hex_color or "").lstrip("#")
    if len(h) != 6:
        h = "FFFFFF"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{b}{g}{r}&".upper()


def _css_hex_to_ass_alpha(opacity: float) -> str:
    """0(투명)~1(불투명) -> ASS 알파(00=불투명, FF=투명 — CSS와 반대라 뒤집는다)."""
    op = max(0.0, min(1.0, opacity))
    return f"&H{round((1 - op) * 255):02X}&".upper()




def _rounded_rect_path(w: float, h: float, r: float) -> str:
    """(0,0)-(w,h) 사각형 안에 둥근 모서리(반지름 r) 벡터 경로를 그린다(ASS \\p 드로잉).
    베지어 근사 상수 0.5523(원을 4개의 3차 베지어로 근사할 때 표준 계수)."""
    r = max(0.0, min(r, w / 2, h / 2))
    k = r * 0.5523
    return (
        f"m {r:.1f} 0 "
        f"l {w - r:.1f} 0 "
        f"b {w - r + k:.1f} 0 {w:.1f} {r - k:.1f} {w:.1f} {r:.1f} "
        f"l {w:.1f} {h - r:.1f} "
        f"b {w:.1f} {h - r + k:.1f} {w - r + k:.1f} {h:.1f} {w - r:.1f} {h:.1f} "
        f"l {r:.1f} {h:.1f} "
        f"b {r - k:.1f} {h:.1f} 0 {h - r + k:.1f} 0 {h - r:.1f} "
        f"l 0 {r:.1f} "
        f"b 0 {r - k:.1f} {r - k:.1f} 0 {r:.1f} 0"
    )


def _split_words_by_wrap(word_texts: list[str], wrap_after: "set[int] | list[int] | None") -> list[str]:
    """단어 목록을 wrap_after 기준으로 나눠 줄 텍스트 목록을 만든다 — _karaoke_text/비카라오케
    분기와 같은 규칙(wrap_after의 각 인덱스가 '그 단어부터 새 줄 시작', 인덱스 자체가 경계)을
    써야 실제 화면 \\N 분할과 같은 자리에 박스가 그려진다. (예전엔 인덱스+1을 경계로 써서
    항상 마지막 줄 하나로 뭉쳐버리는 버그가 있었다 — 박스가 한 줄만 그려지던 원인.)"""
    bounds = [0, *sorted(set(wrap_after or ())), len(word_texts)]
    return [" ".join(word_texts[bounds[i]:bounds[i + 1]]) for i in range(len(bounds) - 1) if bounds[i] < bounds[i + 1]]


def _emit_caption_box_events(
    events: list, word_texts: list[str], wrap_after, font_size: int, font_name: str,
    center_x: float, alignment: int, edge_v: float, start_t: str, end_t: str,
    box_color: str, box_opacity: float, box_radius_pct: float,
    box_width_pct: float = 28.0, box_height_pct: float = 28.0,
    box_offset_x: float = 0.0, box_offset_y: float = 0.0,
) -> None:
    """자막 한 줄(경우에 따라 \\N으로 여러 줄) 뒤에 색 있는 둥근 박스를 깐다. 텍스트는 Layer 1로
    올리고 박스는 Layer 0으로 깔아서(빌드 시 캡션 이벤트 Layer를 1로 바꿔둠) 항상 글자 밑에
    깔리게 한다. 위치는 스타일의 자동 배치를 안 쓰고 직접 계산한다(정렬 2=하단/8=상단 기준
    caption_margin_v와 같은 규칙 — build_ass 본문 주석 참고). 여백·둥글기는 캡컷 '텍스트
    배경' 패널과 같은 % 단위(사용자가 넣어준 캡컷 스크린샷 기준: 둥근 직사각형/높이/너비)."""
    from src.fonts import measure_text_width_px

    sublines = _split_words_by_wrap(word_texts, wrap_after)
    if not sublines:
        return
    line_h = font_size * 1.25
    pad_x, pad_y = font_size * (box_width_pct / 100), font_size * (box_height_pct / 100)
    fill = _css_hex_to_ass_color(box_color)
    alpha = _css_hex_to_ass_alpha(box_opacity)
    n = len(sublines)
    for i, sub in enumerate(sublines):
        top = (edge_v - (n - i) * line_h) if alignment == 2 else (edge_v + i * line_h)
        tw = measure_text_width_px(sub, font_name, font_size) or (len(sub) * font_size * 0.55)
        box_w = tw + pad_x * 2
        box_h = font_size * 1.02 + pad_y * 2
        box_top = top + (line_h - box_h) / 2 + box_offset_y
        box_left = center_x - box_w / 2 + box_offset_x
        radius_px = min(box_w, box_h) / 2 * (max(0.0, min(100.0, box_radius_pct)) / 100)
        path = _rounded_rect_path(box_w, box_h, radius_px)
        events.append(
            f"Dialogue: 0,{start_t},{end_t},CapBox,,0,0,0,,"
            f"{{\\an7\\pos({box_left:.1f},{box_top:.1f})\\p1\\c{fill}\\1a{alpha}\\bord0\\shad0}}{path}{{\\p0}}"
        )


def _ass_time(sec: float) -> str:
    if sec < 0:
        sec = 0
    cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


_ASS_DIALOGUE_RE = re.compile(r"^(Dialogue:\s*-?\d+,)(\d+:\d\d:\d\d\.\d\d),(\d+:\d\d:\d\d\.\d\d),")


def _parse_ass_time(t: str) -> float:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def shift_ass_times(ass_text: str, delta_sec: float) -> str:
    """모든 Dialogue 이벤트를 delta_sec만큼 이동한다(음수면 앞당김). 이동 후 끝이 0 이하인
    이벤트는 버리고, 시작이 0 밑으로 가면 0으로 자른다.

    용도: '실제 결과' 미리보기(render.render_truth_frame). 원본 정지화면 한 장을 입력으로
    쓰면 필터 타임라인이 0에서 시작하므로, 클립 기준 t초에 떠 있어야 할 자막을 0 근처로
    끌어와야 같은 ASS로 그 시점 화면을 그릴 수 있다."""
    out = []
    for line in ass_text.splitlines():
        m = _ASS_DIALOGUE_RE.match(line)
        if m:
            a = _parse_ass_time(m.group(2)) + delta_sec
            b = _parse_ass_time(m.group(3)) + delta_sec
            if b <= 0:
                continue
            line = f"{m.group(1)}{_ass_time(max(0.0, a))},{_ass_time(b)},{line[m.end():]}"
        out.append(line)
    return "\n".join(out) + "\n"


def _karaoke_text(
    words: list[Word], hi_match=None, hi_color: str = "", base_color: str = "",
    wrap_after: "set[int] | list[int] | None" = None,
) -> str:
    r"""단어별 카라오케(\k) 강조 텍스트. 단어 사이의 '쉼(gap)'만큼 \k를 먼저 넣어,
    강조가 실제 목소리보다 앞서 달려나가지 않게 맞춘다(줄 시작 = 첫 단어 start 기준).
    이걸 안 하면 단어 사이 침묵이 무시돼 강조가 목소리를 앞질러 자막이 어긋난다
    (특히 필러 제거로 단어가 빠지면 그 자리 침묵이 커져 더 심해짐).

    hi_match/hi_color가 주어지면 핵심 키워드는 리빌(sung) 색을 형광색으로 바꿔서(\1c) 그
    단어만 형광으로 켜지게 한다 — \r을 쓰지 않아 카라오케 상태를 깨지 않고, 단어 뒤에서
    base_color(원래 리빌색)로 되돌린다. 볼드(\b1/\b0)도 그 단어에만 적용."""
    if not words:
        return ""
    parts: list[str] = []
    prev_end = words[0].start  # 줄은 첫 단어에서 시작 → 그 앞엔 쉼이 없다
    _wrap = set(wrap_after or ())
    for i, w in enumerate(words):
        if i in _wrap:
            # 사용자가 키운 글씨가 한 줄에 안 들어갈 때만 여기서 다음 줄로 넘긴다.
            parts.append(parts.pop().rstrip() if parts else "")
            parts.append("\\N")
        gap_cs = int(round((w.start - prev_end) * 100))
        if gap_cs > 0:
            parts.append(f"{{\\k{gap_cs}}}")  # 쉼: 아무것도 강조 안 하고 시간만 소비
        dur_cs = max(1, int(round((w.end - w.start) * 100)))
        disp = _display_text(w.text)
        if hi_match and hi_color and hi_match(disp):
            parts.append(f"{{\\1c{hi_color}\\b1\\k{dur_cs}}}{disp}{{\\1c{base_color}\\b0}} ")
        else:
            parts.append(f"{{\\k{dur_cs}}}{disp} ")
        prev_end = w.end
    return "".join(parts).strip()


MAX_CAPTION_LINES = 3


def _make_wrap_planner(font_name: str, usable_px: float):
    """(단어들, 원하는 크기) → (줄바꿈 단어 인덱스들, 실제로 쓸 크기) 함수를 만든다.

    규칙은 하나다: **사용자가 고른 크기가 우선**. 한 줄에 안 들어가면 줄을 늘리고
    (최대 MAX_CAPTION_LINES줄, 각 줄 폭이 최대한 고르게), 그래도 넘칠 때만 크기를 줄인다.
    예전엔 무조건 한 줄이라, 크기를 아무리 키워도 가장 긴 줄이 폭에 닿는 순간부터 전체가
    그만큼 다시 작아졌다 — "92 넘으면 더 안 커진다"의 원인(실신고 2026-09-07).
    """
    from itertools import combinations

    from src.fonts import measure_text_width_px

    cache: dict[tuple[str, int], tuple[list[int], int]] = {}

    def _w(text: str, size: int) -> float:
        return measure_text_width_px(text, font_name, size) or 0.0

    def _best_split(word_texts: list[str], size: int, k: int) -> tuple[list[int], float]:
        """단어 경계에서 k줄로 나눌 때: 폭에 **들어가는** 분할 중 말의 경계(_break_score_text)가 가장 자연스러운 것.
        들어가는 분할이 없으면 '가장 긴 줄'이 최소인 분할(= 크기를 줄일 때의 기준)."""
        n = len(word_texts)
        if k <= 1:
            return [], _w(" ".join(word_texts), size)
        best_fit: tuple[float, float, list[int]] | None = None   # (경계 점수 합, -widest, cuts)
        best_any: tuple[list[int], float] | None = None
        for cuts in combinations(range(1, n), k - 1):
            bounds = [0, *cuts, n]
            widest = max(
                _w(" ".join(word_texts[bounds[i]:bounds[i + 1]]), size) for i in range(k)
            )
            if best_any is None or widest < best_any[1]:
                best_any = (list(cuts), widest)
            if widest <= usable_px:
                nat = sum(_break_score_text(word_texts[c - 1], word_texts[c]) for c in cuts)
                # 금지 경계(-100)는 폭이 맞아도 피한다. 점수가 같으면 줄 폭이 고른 쪽.
                cand = (nat, -widest, list(cuts))
                if best_fit is None or cand[:2] > best_fit[:2]:
                    best_fit = cand
        if best_fit is not None and best_fit[0] > -100.0:
            return best_fit[2], -best_fit[1]
        return best_any if best_any else ([], _w(" ".join(word_texts), size))

    def plan(word_texts: list[str], size: int) -> tuple[list[int], int]:
        key = (" ".join(word_texts), size)
        if key in cache:
            return cache[key]
        n = len(word_texts)
        last: tuple[list[int], float] = ([], 0.0)
        for k in range(1, min(MAX_CAPTION_LINES, max(1, n)) + 1):
            cuts, widest = _best_split(word_texts, size, k)
            if not widest or widest <= usable_px:
                cache[key] = (cuts, size)
                return cache[key]
            last = (cuts, widest)
        out = (last[0], max(28, int(size * usable_px / last[1])))
        cache[key] = out
        return out

    return plan


def _split_overwide_lines(lines: list[CaptionLine], wrap_of, size: int) -> list[CaptionLine]:
    """화면 폭을 넘는 자막 줄을 wrap 플래너의 분할점(말의 경계)에서 순차 표시되는 1줄 조각들로 나눈다.
    각 조각은 자기 첫 단어 시각에 뜨고 다음 조각이 뜰 때까지 남는다(첫 조각은 원래 줄 시작, 끝 조각은 원래 줄 끝)."""
    def _fits(ws: list[Word]) -> bool:
        return len(ws) <= 1 or not wrap_of([_display_text(w.text) for w in ws], size)[0]

    def _pieces(ws: list[Word]) -> list[list[Word]]:
        # 한 번에 k등분하면 '망한다고요? 내 뜻과'처럼 문장 끝을 넘겨 묶는다 → 가장 자연스러운
        # 경계(문장 끝 > 절 끝 …, 같으면 양쪽 길이가 고른 곳)에서 둘로 나누고 넘치는 쪽만 다시 나눈다.
        if _fits(ws):
            return [ws]
        texts = [_display_text(w.text) for w in ws]
        total = len("".join(texts))
        best_c, best_key = 1, None
        for c in range(1, len(ws)):
            left = len("".join(texts[:c]))
            key = (_break_score_text(texts[c - 1], texts[c]), -abs(total - 2 * left))
            if best_key is None or key > best_key:
                best_c, best_key = c, key
        return _pieces(ws[:best_c]) + _pieces(ws[best_c:])

    out: list[CaptionLine] = []
    for ln in lines:
        pieces = _pieces(ln.words)
        if len(pieces) == 1:
            out.append(ln)
            continue
        for k, ws in enumerate(pieces):
            st = ln.start if k == 0 else max(ln.start, ws[0].start)
            en = min(ln.end, pieces[k + 1][0].start) if k + 1 < len(pieces) else ln.end
            out.append(CaptionLine(start=st, end=max(en, st + 0.05), words=ws))
    return out


def _fit_title_font_size(
    text: str, max_size: int, min_size: int, available_width_px: int, char_width_ratio: float = 0.62,
    font_family: str = "", available_height_px: int = 0,
) -> int:
    """제목 폰트 크기를 정한다: (여러 줄이면 가장 긴 줄이) 폭에 들어가도록 상한을 잡는다.

    사용자가 팝업에서 제목을 직접 수정하며 Enter로 줄바꿈(\\n)할 수 있게 되면서, 이 함수도
    여러 줄을 지원한다: 폭은 '가장 긴 줄' 기준으로 맞추고, 높이는 줄 수 × 줄높이가
    available_height_px(영상 박스 위 여백)를 넘지 않게 상한을 건다(제목이 영상과 겹침 방지).

    font_family가 주어지고 그 폰트 파일을 찾을 수 있으면 실제 글리프 폭(fonts.py
    measure_text_width_px)으로 정확히 계산한다 — 미리보기(브라우저, 같은 폰트 파일)와
    렌더(libass) 크기가 어긋나던 문제의 근본 원인 수정. 측정 불가하면 char_width_ratio 근사."""
    if not text:
        return max_size
    lines = text.split("\n")
    non_empty = [ln for ln in lines if ln.strip()] or [text]
    size = max_size
    measure = None
    coeff = 1.0
    if font_family:
        from src.fonts import ass_size_coeff
        from src.fonts import measure_text_width_px as measure
        # libass는 Fontsize를 셀 높이로 보아 글자를 em 기준보다 작게(Gmarket ≈0.87배) 그린다.
        # em 기준 폭으로 재면 실제보다 ~15% 넓게 판정해 맞는 제목까지 줄였다
        # (팝업에서 97로 맞춘 제목이 영상엔 85로 나오던 원인).
        coeff = ass_size_coeff(font_family)
    for ln in non_empty:
        w = measure(ln, font_family, max_size) if measure else None
        if w is not None:
            w *= coeff
        if w is not None and w > 0:
            if w > available_width_px:
                size = min(size, int(available_width_px / w * max_size))
        else:
            approx = int(available_width_px / (max(1, len(ln)) * char_width_ratio))
            size = min(size, approx)
    if available_height_px and available_height_px > 0:
        # 줄높이 ≈ 1.25×글자크기. 줄 수(빈 줄 포함)만큼 쌓여도 여백을 안 넘게.
        height_cap = int(available_height_px / (max(1, len(lines)) * 1.25))
        size = min(size, height_cap)
    return max(min_size, min(max_size, size))


def warp_time(t: float, first_sec: float, factor: float) -> float:
    """훅 배속(초반 first_sec초를 factor배로 빠르게)이 적용된 '출력 타임라인'에서의 시각.

    렌더(ffmpeg setpts/atempo)와 자막(ASS 이벤트 시각)이 이 함수 하나를 공유해야 자막이
    영상과 정확히 맞는다. 초반 구간은 압축되고(t/factor), 그 이후는 압축량만큼 통째로 당겨진다.
    factor<=1 또는 first_sec<=0이면 항등(원래 시각)."""
    if factor <= 1.0 or first_sec <= 0:
        return t
    if t <= first_sec:
        return t / factor
    return first_sec / factor + (t - first_sec)


def _snap_word_starts_to_voice(
    words: list[Word], silences: list[tuple[float, float]]
) -> list[Word]:
    """Whisper가 단어 앞의 침묵을 단어 발화 시간에 흡수하는 문제를 실제 오디오 기준으로 교정한다.

    실측: 쉼(pause) 다음 첫 단어의 start가 실제 발화보다 1~1.8초 이르게 찍혀
    ('아우르' \\k182 = 1.82초처럼 단어 하나가 침묵 전체를 차지), 자막 줄이 목사님이
    말을 시작하기 한참 전에 미리 떠서 "자막이 말보다 빠르다"고 체감된다.
    ffmpeg silencedetect로 잰 무음 구간(silences, 클립 상대시간)을 받아, 단어 구간을
    무음이 덮고 있으면 start를 무음이 끝나는 지점(= 실제 발화 시작) 직전으로 민다.

    조건: 무음이 단어 시작 부근(start+0.35 이내)에서 시작하고, 단어가 끝나기 전에
    무음이 끝나는 경우만. (단어 중간·끝의 무음은 말끝 여운이므로 건드리지 않는다.)"""
    if not silences:
        return words
    out: list[Word] = []
    for w in words:
        new_start = w.start
        for s, e in silences:
            if s <= w.start + 0.35 and w.start + 0.15 < e <= w.end + 0.1:
                new_start = max(new_start, e - 0.08)
        out.append(Word(start=new_start, end=max(w.end, new_start + 0.05), text=w.text))
    return out


def _pull_words_out_of_pause_cuts(words: list, keep_segments, voice_silences) -> list:
    """쉼 조이기(render.tighten_pauses)로 들어낸 '쉼' 위에 걸친 단어를 말이 실제로 있는 쪽으로 옮긴다.

    점프컷(문장을 들어낸 자리)과 달리 쉼을 줄인 자리에는 들어낸 말이 없다. 그런데 whisper는 쉼을 옆 단어의
    길이에 흡수하므로(단어 시작이 쉼 머리에 놓임) 그 단어가 '들어낸 곳의 단어'로 판정돼 자막에서 빠졌다
    (실측 2026-12-29 CY3XYY7Dj-U: "입학이 취소됐어요"·"섰을"·"너 (누구냐)"·"어떻게"가 화면에서 실종).
    들어낸 틈이 실제 무음(voice_silences)에 덮여 있을 때만 손댄다 — 점프컷 틈은 그대로 둔다."""
    if not keep_segments or len(keep_segments) < 2 or not voice_silences:
        return words
    gaps = []
    for (_, g0), (g1, _) in zip(keep_segments, keep_segments[1:]):
        if g1 - g0 < 0.2:
            continue
        if any(s <= g0 + 0.05 and e >= g1 - 0.05 for s, e in voice_silences):
            gaps.append((g0, g1))
    if not gaps:
        return words
    out = []
    for w in words:
        st, en = w.start, w.end
        for g0, g1 in gaps:
            if en <= g0 or st >= g1:
                continue
            before, after = max(0.0, g0 - st), max(0.0, en - g1)
            if after >= before:      # 쉼을 앞에 흡수한 단어: 쉼이 끝난 뒤가 실제 발화
                st = g1
                en = max(en, st + 0.15)
            else:                    # 쉼을 뒤에 흡수한 단어: 쉼 시작 전에 끝난다
                en = g0
                st = min(st, en - 0.15)
        out.append(Word(start=st, end=en, text=w.text))
    return out


def _in_keep(start: float, end: float, keep_segments: list[tuple[float, float]]) -> tuple[float, float] | None:
    """[start,end]가 절반 이상 걸친 '남기는 구간'을 돌려준다. 점프컷으로 들어낸 곳에 있으면 None.
    (2026-09-27 실신고 "중간에 자른 부분인데 자막은 그대로 다 나와 있다" — 들어낸 문장의 자막은
    잘린 경계에 0.05초짜리로 몰려 번쩍이거나, 편집 자막 경로에선 아예 원래 시각으로 떠서 뒤가 밀렸다.)"""
    length = max(1e-6, end - start)
    for a, b in keep_segments:
        if (min(end, b) - max(start, a)) >= 0.5 * length or a <= (start + end) / 2 <= b:
            return a, b
    return None


def _line_keep_seg(start: float, end: float, keep_segments) -> tuple[float, float] | None:
    """자막 '줄'용 판정: 단어용 _in_keep(절반 이상 겹침)보다 너그럽다. 가장 많이 겹치는 남김 구간을
    고르고, 그 겹침이 0.3초 이상이면 살린다. (2026-10-27 실신고 "40여 명의 저자가가 사라졌다" —
    줄 시각이 잘린 구간까지 늘어나 있으면(6.5초 중 실제 말은 뒤 1.4초) 절반 규칙에 걸려 통째로 버려졌고,
    팝업도 같은 규칙으로 목록에서 빼서 다시 저장하는 순간 영구 삭제됐다.)"""
    seg = _in_keep(start, end, keep_segments)
    if seg is not None:
        return seg
    best, best_ov = None, 0.0
    for a, b in keep_segments:
        ov = min(end, b) - max(start, a)
        if ov > best_ov:
            best, best_ov = (a, b), ov
    return best if best_ov >= 0.3 else None


def _apply_keep_to_lines(lines: list[CaptionLine], keep_segments) -> list[CaptionLine]:
    """편집 자막(원본 시각 기준 줄)을 점프컷 타임라인으로: 들어낸 곳의 줄은 버리고, 남은 줄은 새 시각으로."""
    out: list[CaptionLine] = []
    for ln in lines:
        seg = _line_keep_seg(ln.start, ln.end, keep_segments)
        if seg is None:
            continue
        s0 = _remap_after_silence_removal(max(ln.start, seg[0]), keep_segments)
        e0 = _remap_after_silence_removal(min(ln.end, seg[1]), keep_segments)
        e0 = max(e0, s0 + 0.05)
        out.append(CaptionLine(start=s0, end=e0, words=_distribute_by_chars([w.text for w in ln.words], s0, e0)))
    return out


def _remap_after_silence_removal(t: float, keep_segments: list[tuple[float, float]]) -> float:
    """무음 제거로 압축된 새 타임라인 기준으로 시간을 다시 계산한다.

    render.py가 무음 구간을 select 필터로 걷어내면 영상/오디오는 짧아지는데,
    자막(ASS) 타임스탬프가 원본(무음 포함) 기준 그대로면 뒤로 갈수록 자막이 밀린다
    (예: 10초 지점에 3초 무음이 있었다면, 그 뒤 모든 대사가 실제 화면보다 자막이
    3초 늦게 뜬다). keep_segments는 실제로 남긴 (원본시작, 원본끝) 구간 목록이며,
    이걸 이어붙인 새 타임라인 상의 위치로 t를 변환한다.
    """
    cursor_new = 0.0
    for seg_start, seg_end in keep_segments:
        seg_len = seg_end - seg_start
        if t < seg_start:
            return cursor_new  # 제거된(무음) 구간 안 -> 다음 유지 구간 시작점으로 스냅
        if t <= seg_end:
            return cursor_new + (t - seg_start)
        cursor_new += seg_len
    return cursor_new  # 마지막 유지 구간 이후


def _is_final_word(text: str) -> bool:
    t = (text or "").strip().rstrip('"\'”’)』」')
    return bool(t) and t[-1] in ".?!…"


def snap_ranges_to_words(
    ranges: list, segments: list, tol_back: float = 1.5, real_gap: float = 0.3,
) -> list[list[float]]:
    """구간(절대초) 가장자리를 정밀 전사 단어 경계에 맞춘다 — 단어를 반 토막 내거나 앞 문장 꼬리·
    다음 문장 머리를 한 글자 끼워 넣지 않게.

    왜: 선정·점프컷(keep_ranges)은 유튜브 자동자막 시각으로 잘라서 정밀 단어와 0.3~0.5초 어긋난다.
    실측 2026-10-27(Nq9ZP8NiHQ0): 시작 963.48인데 '두'는 962.90~963.56 → '번째는 성경이'로 시작,
    끝 1100.60인데 다음 문장 '세'(1100.42~)가 걸쳐 '있는 것입니다 세', 점프컷 이음새에선
    '뭘로'+'명의 저자가', '왕도'+'주시고'처럼 반 토막 단어가 붙어 **전사는 맞는데 자막이 틀린** 결과.

    규칙(가장자리에 걸친 단어 w 기준):
      시작: w가 문장 끝(.?!)이면 그 뒤로 민다(앞 문장 꼬리 제거). 아니면 w 시작까지 당긴다
            (앞 단어 끝을 넘지 않게, tol_back초 이내일 때만 — 아니면 뒤로 민다).
      끝:  w가 새 문장의 첫 단어(앞 단어가 문장 끝)거나 60% 미만만 걸쳤으면 w 앞에서 자른다.
            아니면 w 끝까지 늘린다(다음 단어 시작을 넘지 않게).
    점프컷 조각 사이 간격이 real_gap 미만(사용자가 자르기만 하고 지우지 않은 분할)이면 그 안쪽
    가장자리는 건드리지 않는다. 결과는 시간 순 단조(겹침 없음)."""
    words = sorted(
        (w for s in (segments or []) for w in (getattr(s, "words", None) or [])
         if (w.text or "").strip() and 0 < w.end - w.start <= 2.5),
        key=lambda w: w.start,
    )
    out = [[float(a), float(b)] for a, b in (ranges or []) if float(b) > float(a)]
    if not words or not out:
        return out

    def _overlapping(t: float) -> int | None:
        for i, w in enumerate(words):
            if w.start < t < w.end:
                return i
            if w.start >= t:
                break
        return None

    orig = [list(r) for r in out]
    n = len(out)
    for k in range(n):
        a, b = out[k]
        if k == 0 or orig[k][0] - orig[k - 1][1] >= real_gap:
            i = _overlapping(a)
            if i is not None:
                w = words[i]
                if _is_final_word(w.text) or a - w.start > tol_back:
                    a = min(w.end + 0.02, b - 0.5)
                else:
                    prev_end = words[i - 1].end if i > 0 else 0.0
                    a = max(w.start - 0.05, prev_end, 0.0)
        if k == n - 1 or orig[k + 1][0] - orig[k][1] >= real_gap:
            i = _overlapping(b)
            if i is not None:
                w = words[i]
                starts_sentence = i > 0 and _is_final_word(words[i - 1].text)
                frac = (b - w.start) / max(1e-6, w.end - w.start)
                if starts_sentence or frac < 0.6:
                    b = max(w.start - 0.02, a + 0.5)
                else:
                    nxt = words[i + 1].start if i + 1 < len(words) else w.end + 1.0
                    b = min(w.end + 0.05, nxt)
        out[k] = [round(a, 3), round(b, 3)]
    for k in range(1, n):
        if out[k][0] < out[k - 1][1]:
            out[k][0] = out[k - 1][1]
    return [r for r in out if r[1] - r[0] > 0.1]


def snap_clip_ranges(clip, segments: list) -> tuple[float, float, list[list[float]]]:
    """클립의 (start, end, keep_ranges)를 정밀 단어 경계에 맞춘 값으로 돌려준다(snap_ranges_to_words).
    렌더(main.render_selected)와 편집기 초안·팝업(web_app)이 반드시 같은 함수를 써야 미리보기=결과물."""
    kr = [[float(a), float(b)] for a, b in (getattr(clip, "keep_ranges", None) or [])]
    ranges = kr if len(kr) >= 2 else [[float(clip.start), float(clip.end)]]
    snapped = snap_ranges_to_words(ranges, segments)
    if not snapped:
        return float(clip.start), float(clip.end), kr if len(kr) >= 2 else []
    return snapped[0][0], snapped[-1][1], (snapped if len(snapped) > 1 else [])


def _y_position(resolution: tuple[int, int], position: str, safe_bottom_pct: float) -> int:
    width, height = resolution
    if position == "center":
        return height // 2
    # bottom: 안전 영역(하단 UI) 바로 위에 배치
    return int(height * (1 - safe_bottom_pct) - 40)


TITLE_CENTER_RATIO = 0.56
CAPTION_GAP_BELOW_VIDEO = 100


def captions_cfg_for_clip(config_captions: dict, clip) -> dict:
    """설교 클립은 자막 기본 크기를 sermon_font_scale배로(2026-09-27 "설교 기본 자막 크기 키워줘").
    찬양은 그대로. 렌더와 편집기 미리보기가 반드시 이 함수 하나로 같은 크기를 얻어야 한다."""
    if getattr(clip, "clip_type", "") == "praise":
        return config_captions
    scale = float(config_captions.get("sermon_font_scale", 1.0) or 1.0)
    if abs(scale - 1.0) < 1e-3:
        return config_captions
    return {**config_captions, "font_size": int(round(int(config_captions.get("font_size", 72)) * scale))}


def compute_card_margins(card_layout: dict, resolution: tuple[int, int]) -> tuple[int, int]:
    """카드 레이아웃에서 제목/캡션의 기본(오프셋 적용 전) MarginV를 계산한다.
    build_ass()와 위치 편집 웹 UI(web_app.py)가 반드시 같은 값을 써야 미리보기가
    실제 렌더링과 일치하므로, 계산 로직을 이 함수 하나로 모은다."""
    video_box_y = card_layout["video_box_y"]
    # 제목 위치 변천: 중앙정렬 → "더 위쪽으로"(2026-08-24) 요청에 최상단 24px 고정 →
    # "너무 위쪽"(2026-09-02) 피드백. 24px는 폰 상단 상태바·쇼츠 UI가 덮는 위험 지역이었다
    # (과교정). 이제 상단 안전영역(높이의 6% ≈ 115px)에 붙인다 — 위쪽이되 UI에 안 가리고,
    # 제목 블록(최대 2줄)이 영상 박스 위 여백 안에 들어온다. 세부 취향은 편집기 드래그로.
    # 2026-09-27 "기본 제목 위치가 왜 이렇게 올라가 있냐": 상단 6%(115px) 고정이라 영상 박스(y≈660)와
    # 470px 넘게 떨어져 둥 떠 있었다. 사용자가 직접 내린 제목들을 재 보니 제목 '중심'이 안전영역
    # 윗선~영상 박스 윗선 사이 56% 지점(≈420px)에 있었다(1줄·2줄 모두) → 그 지점을 제목 중심으로 둔다.
    # 반환값은 이제 제목 블록의 **세로 중심 y**다(렌더는 n5+\pos, 미리보기는 translate(-50%,-50%)).
    # 중심 기준이라 제목 크기·줄 수가 바뀌어도 미리보기와 렌더가 어긋나지 않는다.
    safe_top = max(24, int(resolution[1] * 0.06))
    title_margin_v = int(safe_top + TITLE_CENTER_RATIO * max(0, video_box_y - safe_top))
    video_box_bottom = video_box_y + card_layout["video_box_height"]
    # 자막 기본 위치: 영상 박스 아래 60→100px(2026-09-27 "기본 자막 조금 아래로").
    caption_margin_v = video_box_bottom + CAPTION_GAP_BELOW_VIDEO
    return title_margin_v, caption_margin_v


def build_ass(
    clip_words: list[Word],
    clip_start: float,
    clip_end: float,
    resolution: tuple[int, int],
    font_family: str,
    font_size: int,
    primary_color: str,
    outline_color: str,
    outline_width: int,
    karaoke_highlight_color: str,
    max_words_per_line: int,
    position: str,
    safe_area_bottom_pct: float,
    safe_area_top_pct: float,
    template: str = "karaoke",
    hook_text: str | None = None,
    hook_duration_sec: float = 3.0,
    clip_duration: float = 0.0,
    hook_always_on: bool = False,
    title_font_size: int | None = None,
    title_font_family: str | None = None,
    card_layout: dict | None = None,
    keep_segments: list[tuple[float, float]] | None = None,
    title_offset_x: float = 0.0,
    title_offset_y: float = 0.0,
    caption_offset_x: float = 0.0,
    caption_offset_y: float = 0.0,
    caption_overrides: list | None = None,
    text_fixer=None,  # 줄 텍스트 목록 → 교정된 목록(1:1). 렌더 직전 추임새 제거·문맥 교정(src/caption_autofix)
    line_builder=None,  # (단어들, max_units, max_wpl) → 줄 목록|None. 모델이 뜻 단위로 묶고 교정(src/caption_autofix)
    title_font_override: str = "",
    title_size_override: int = 0,
    title_align: str = "",
    title_spacing: float = 0.0,
    caption_font_override: str = "",
    caption_size_override: int = 0,
    caption_size_en_override: int = 0,
    caption_align: str = "",
    caption_spacing: float = 0.0,
    voice_silences: list[tuple[float, float]] | None = None,
    sync_offset_sec: float = 0.0,
    hook_speedup: tuple[float, float] | None = None,
    highlight_keywords: list[str] | None = None,
    highlight_color: str = "",
    animate: bool = False,
    highlight_style: str = "fill",
    bilingual_overrides: list | None = None,
    free_texts: list | None = None,
    caption_text_color: str = "",
    caption_box: bool = False,
    caption_box_color: str = "#000000",
    caption_box_opacity: float = 0.55,
    caption_box_radius: float = 40.0,
    caption_box_width_pct: float = 28.0,
    caption_box_height_pct: float = 28.0,
    caption_box_offset_x: float = 0.0,
    caption_box_offset_y: float = 0.0,
    caption_bold: bool = True,
    caption_italic: bool = False,
    caption_underline: bool = False,
    caption_text_opacity: float = 1.0,
    caption_outline_enabled: bool = True,
    caption_outline_color_override: str = "",
    caption_outline_width_override: float = -1.0,
    caption_glow: bool = False,
    caption_glow_color: str = "",
    auto_translate_bilingual: bool = False,
    auto_translate_en_only: bool = False,
    auto_translate_model: str = "",
) -> str:
    """클립 하나에 대한 ASS 자막 문자열을 생성한다.

    clip_words의 타임스탬프는 원본(절대) 기준이며, 여기서 clip_start를 빼서
    클립 내부 상대 시간으로 변환한다.

    card_layout이 주어지면(카드형 레이아웃): 제목은 화면 최상단에 고정하고,
    캡션은 영상 박스 바로 아래 흰 여백 영역에 배치한다.
    card_layout이 None이면(레거시 blur/crop/pad): 기존처럼 영상 위에 오버레이한다.
    """
    width, height = resolution
    # 편집기에서 고른 글꼴/크기가 있으면 그것을 우선 사용(빈 값/0이면 config 기본값).
    font_name = caption_font_override or font_family
    caption_size = caption_size_override or font_size
    title_font_name = title_font_override or title_font_family or font_family
    max_title_size = title_size_override or title_font_size or int(font_size * 1.3)
    # 사용자가 지정한 크기(max_title_size)를 상한으로 삼되, (가장 긴 줄이) 폭을 넘으면 줄인다.
    # 제목이 여러 줄(사용자가 Enter로 줄바꿈)이면 영상 박스 위 여백 안에 다 들어가도록 높이도 제한.
    title_avail_h = 0
    if card_layout and card_layout.get("video_box_y"):
        _title_top = max(24, int(height * 0.06))
        title_avail_h = max(80, int(card_layout["video_box_y"]) - _title_top - 20)
    title_size = _fit_title_font_size(
        hook_text or "", max_title_size, min_size=min(font_size, max_title_size),
        available_width_px=width - 80, font_family=title_font_name,
        available_height_px=title_avail_h,
    )

    def _align_num(a: str, default: int) -> int:
        # 카드 레이아웃은 상단 기준(7/8/9)으로 배치해야 MarginV 위치 계산과 맞는다.
        return {"left": 7, "center": 8, "right": 9}.get(a, default)

    # 위치 편집 웹 UI에서 사용자가 드래그로 조정한 픽셀 오프셋. MarginV는 커질수록 텍스트가
    # 아래로 내려가므로(상단 기준 정렬), offset_y를 그대로 더하면 된다. 좌우는 중앙 정렬
    # 기준 MarginL/MarginR을 반대 방향으로 움직여서 중심을 offset_x만큼 이동시킨다.
    # 오버레이 모드(card 없음 = 업로드 찬양 등)는 세로 쇼츠에서 우측 버튼 기둥(좋아요/댓글,
    # 화면 우측 ~13%)과 겹치지 않게 좌우 여백을 준다. 11%였을 때는 자막 최대 폭이 78%
    # (11%~89%)라 우측 안전영역(87%~100%) 시작선을 2%p 침범할 수 있었다(스튜디오 미리보기
    # 가이드선 침범 실신고 2026-09-06) — 여백을 안전영역 폭(13%)보다 넉넉히 15%로 올려
    # 자막 최대 폭 70%(15%~85%)가 안전영역(87%~)에 절대 안 닿게 한다.
    base_margin_lr = 40 if card_layout else max(40, int(width * 0.15))
    title_margin_l = max(0, base_margin_lr + title_offset_x)
    title_margin_r = max(0, base_margin_lr - title_offset_x)
    caption_margin_l = max(0, base_margin_lr + caption_offset_x)
    caption_margin_r = max(0, base_margin_lr - caption_offset_x)

    if card_layout:
        # 제목을 상단 고정이 아니라 영상 박스 바로 위, 가깝게 붙여서 배치한다
        # (요청: "제목을 영상 쪽으로 훨씬 아래로 내려라").
        # 이제 한 줄로 고정되므로 줄 높이는 1줄 기준으로만 여백을 잡으면 된다.
        title_margin_v, caption_margin_v = compute_card_margins(card_layout, resolution)
        title_margin_v = max(0, title_margin_v + title_offset_y)
        caption_margin_v = max(0, caption_margin_v + caption_offset_y)
        caption_alignment = _align_num(caption_align, 8)  # 상단 기준(7/8/9), 기본 중앙
        title_alignment = _align_num(title_align, 8)
    else:
        y = _y_position(resolution, position, safe_area_bottom_pct)
        title_margin_v = max(0, int(height * safe_area_top_pct) + title_offset_y)
        # 하단 기준(Alignment 2)에서 MarginV는 '화면 아래에서 띄우는 거리'라, offset_y를
        # 더하면 자막이 **위로** 올라간다. 그런데 편집기 미리보기 세 곳(스튜디오·확인 팝업·
        # 편집 페이지)은 전부 top = 기준선 + y 로 그려 +y를 '아래로'로 보여준다 — 부호가
        # 반대라 스튜디오에서 자막을 내려도 실제 영상에선 올라갔다("y축이 저장이 안 된다"
        # 실신고 2026-09-07). 미리보기 쪽이 사용자가 보는 기준이므로 렌더를 맞춘다.
        caption_margin_v = max(0, height - y - caption_offset_y)
        caption_alignment = 2  # 하단 기준 (기존 방식)
        title_alignment = 8

    # Fontname은 폰트 파일명이 아니라 폰트 내부에 등록된 family name과 일치해야 libass가 찾는다.
    # (render.py가 font_path의 디렉터리를 fontsdir로 넘겨 해당 폴더의 폰트 파일들을 스캔하게 한다)

    # 카라오케 색 규칙: ASS \k는 "말하기 전=SecondaryColour, 말한 후=PrimaryColour"로 칠한다.
    # 따라서 '말소리를 따라 강조색으로 켜지게' 하려면 카라오케일 때 Primary=강조색(연두),
    # Secondary=기본색(검정)이어야 한다. (기존엔 반대로 되어 있어 단어가 연두로 떴다가 검정으로
    # 꺼지는 반전 버그가 있었음.) 비카라오케 템플릿은 Primary=기본색 그대로 둔다.
    # 스튜디오에서 고른 자막 글자색(캡컷 스타일 프리셋). 빈 값이면 config 기본 색 그대로.
    if caption_text_color:
        primary_color = _css_hex_to_ass_color(caption_text_color)
    if template == "karaoke":
        cap_primary, cap_secondary = karaoke_highlight_color, primary_color
    else:
        cap_primary, cap_secondary = primary_color, karaoke_highlight_color

    # 캡컷 '패턴'(B/U/I)·'획'(외곽선) — 사용자가 넣어준 캡컷 스크린샷 항목을 그대로 노출.
    # ASS Style의 Bold/Italic/Underline은 -1(켜짐)/0(꺼짐), Outline은 너비(0=획 없음).
    cap_bold = -1 if caption_bold else 0
    cap_italic = -1 if caption_italic else 0
    cap_underline = -1 if caption_underline else 0
    cap_outline_color = _css_hex_to_ass_color(caption_outline_color_override) if caption_outline_color_override else outline_color
    cap_outline_width = caption_outline_width_override if caption_outline_width_override >= 0 else outline_width
    if not caption_outline_enabled:
        cap_outline_width = 0
    # 텍스트 자체의 불투명도(박스 불투명도와 별개) — Primary/Secondary 둘 다에 걸어야
    # 카라오케(말하기 전/후 색이 바뀌는 동안)에도 계속 같은 투명도를 유지한다.
    cap_alpha_tag = ""
    if caption_text_opacity < 0.999:
        a = _css_hex_to_ass_alpha(caption_text_opacity)
        cap_alpha_tag = f"\\1a{a}\\2a{a}\\3a{a}"
    # 글로우: 외곽선을 두껍게+흐리게(\\blur) 만들어 은은하게 번지는 효과를 낸다(사용자 스샷의
    # '글로우' 항목). 진짜 별도 발광 레이어를 새로 그리는 대신 같은 텍스트의 획 렌더만
    # 바꾸는 방식이라 위치 계산이 필요 없고 항상 글자와 정확히 겹친다.
    cap_glow_tag = ""
    if caption_glow:
        glow_c = _css_hex_to_ass_color(caption_glow_color) if caption_glow_color else cap_primary
        cap_glow_tag = f"\\blur6\\3c{glow_c}\\bord{max(cap_outline_width, 6):.0f}"

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font_name},{caption_size},{cap_primary},{cap_secondary},{cap_outline_color},&H00000000,{cap_bold},{cap_italic},{cap_underline},0,100,100,{caption_spacing},0,1,{cap_outline_width},0,{caption_alignment},{caption_margin_l},{caption_margin_r},{caption_margin_v},1
Style: Hook,{title_font_name},{title_size},{primary_color},{karaoke_highlight_color},{outline_color},&H00000000,-1,0,0,0,100,100,{title_spacing},0,1,{outline_width + 1},0,{title_alignment},{title_margin_l},{title_margin_r},{title_margin_v},1
Style: FreeText,{font_name},{caption_size},{primary_color},{karaoke_highlight_color},{outline_color},&H00000000,-1,0,0,0,100,100,0,0,1,{outline_width},0,8,0,0,0,1
Style: CapBox,{font_name},{caption_size},&H00FFFFFF&,&H00FFFFFF&,&H00000000&,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []

    # 자유 텍스트 트랙(스튜디오 '+' 로 만든 요소들). 자막 줄과 달리 자기 화면 위치(x,y)를
    # \pos로 직접 지정한다 — Alignment 8(상단 중앙) 기준으로 미리보기(top=y, 중앙정렬)와
    # 픽셀 좌표를 그대로 맞춘다. cx = 화면 가로 중앙 + x(미리보기 pX와 같은 규약).
    for ft in (free_texts or []):
        try:
            ft_start = float(ft["start"]) - clip_start
            ft_end = float(ft["end"]) - clip_start
        except (KeyError, TypeError, ValueError):
            continue
        ft_text = _clean_word_text(str(ft.get("text", "")))
        if not ft_text or ft_end - ft_start <= 0.05:
            continue
        cx = width / 2 + float(ft.get("x", 0) or 0)
        cy = float(ft.get("y", 0) or 0)
        fsz = int(ft.get("size", 0) or 0) or caption_size
        disp = "\\N".join(_display_text(ln) for ln in ft_text.split("\n"))
        override = "{\\an8\\pos(%.1f,%.1f)\\fs%d}" % (cx, cy, fsz)
        events.append(
            f"Dialogue: 0,{_ass_time(max(0.0, ft_start))},{_ass_time(max(0.0, ft_end))},FreeText,,0,0,0,,{override}{disp}"
        )

    # 무음 제거 후 실제 최종 영상 길이 (keep_segments가 있으면 원본 clip_duration보다 짧다)
    final_duration = (
        sum(e - s for s, e in keep_segments) if keep_segments else clip_duration
    )

    # 훅 배속(초반 first_sec초를 factor배로): 자막 이벤트 시각도 렌더(setpts/atempo)와
    # 같은 워프를 태워야 영상과 맞는다. 항등(None/factor<=1)이면 원래 시각 그대로.
    _wf, _wk = hook_speedup if hook_speedup else (0.0, 1.0)

    # 자막 키워드 형광 강조(선택): highlight_color가 있고 강조어가 매칭될 때만 적용.
    # 카라오케 템플릿은 이미 단어별로 색이 움직이므로 정적(비카라오케) 자막에만 칠한다.
    _hi_match = _make_highlight_matcher(highlight_keywords) if highlight_color else None

    def _w(t: float) -> float:
        return warp_time(t, _wf, _wk)

    def _warp_line(line: CaptionLine) -> CaptionLine:
        if _wk <= 1.0 or _wf <= 0:
            return line
        return CaptionLine(
            start=_w(line.start), end=_w(line.end),
            words=[Word(start=_w(w.start), end=_w(w.end), text=w.text) for w in line.words],
        )

    if hook_text:
        hook_end = final_duration if (hook_always_on and final_duration > 0) else hook_duration_sec
        hook_end = _w(hook_end)  # 배속된 최종 길이에 맞춰 제목 표시 끝도 당긴다
        # 캡션은 _display_text/_karaoke_text가 끝 마침표를 떼지만, 제목(Hook)은 그 경로를
        # 안 타서 모델이 붙인 마침표가 그대로 나갈 수 있었다("자막 끝마다 점" 원인 중 하나).
        # 사용자가 팝업에서 Enter로 넣은 줄바꿈(\n)은 ASS의 강제 줄바꿈(\N)으로 변환한다.
        title_disp = "\\N".join(_display_text(ln) for ln in (hook_text or "").split("\n"))
        if animate:
            # 제목 등장 '팝': 살짝 작게+투명하게 시작해 살짝 오버슈트했다가 제자리로(스케일)
            # + 페이드인. 모션그래픽 옵션(사용자 요청, 인스타 레퍼런스의 타이틀 애니메이션).
            title_disp = (
                "{\\fad(180,0)\\fscx78\\fscy78"
                "\\t(0,220,\\fscx106\\fscy106)\\t(220,320,\\fscx100\\fscy100)}"
                + title_disp
            )
        if card_layout:
            # 카드형: 제목 블록의 중심을 compute_card_margins의 중심 y(+offset)에 둔다(n4/5/6 = 세로 가운데).
            _an = {7: 4, 8: 5, 9: 6}.get(title_alignment, 5)
            _px = {4: title_margin_l, 5: (title_margin_l + width - title_margin_r) // 2, 6: width - title_margin_r}[_an]
            title_disp = f"{{\\an{_an}\\pos({_px},{title_margin_v})}}" + title_disp
        events.append(
            f"Dialogue: 0,{_ass_time(0)},{_ass_time(hook_end)},Hook,,0,0,0,,{title_disp}"
        )

    def _emit_line(
        line: CaptionLine, extra_text: str = "", prefix_text: str = "",
        wrap_after: "set[int] | list[int] | None" = None,
    ) -> None:
        # sync_offset_sec: 자막 표시를 오디오 대비 일괄 지연(+)/선행(-)하는 전역 노브.
        # 유튜브 자동자막 단어 시각이 전반적으로 0.2~0.5초 이른 '상시 리드'는 무음 교정
        # (긴 쉼만 잡음)으로는 안 잡혀서, 최종 이벤트 시각에서 통째로 민다. 카라오케 \k는
        # 라인 시작 기준 상대값이라 라인과 함께 자연히 밀린다.
        line = _warp_line(line)  # 훅 배속 반영(항등이면 그대로)
        start_t = _ass_time(max(0.0, line.start + sync_offset_sec))
        end_t = _ass_time(max(0.0, line.end + sync_offset_sec))
        if template == "karaoke":
            text = _karaoke_text(line.words, _hi_match, highlight_color, cap_primary, wrap_after)
        else:
            parts = []
            _wrap = set(wrap_after or ())
            for i, w in enumerate(line.words):
                disp = _display_text(w.text)
                if _hi_match and _hi_match(disp):
                    disp = _highlight_wrap(disp, highlight_color, highlight_style)
                parts.append(("\\N" if i in _wrap else "") + disp)
            text = " ".join(parts).replace(" \\N", "\\N")
        # 불투명도·글로우는 모든 자막 줄에 똑같이 걸린다(캡컷 스크린샷의 '혼합'/'글로우' 항목).
        # override 태그는 반드시 {}로 감싸야 한다 — 안 감싸면 그대로 글자로 찍힌다.
        style_prefix = ("{" + cap_alpha_tag + cap_glow_tag + "}") if (cap_alpha_tag or cap_glow_tag) else ""
        text = style_prefix + prefix_text + text + extra_text  # prefix=줄별 폰트 축소(\fs), extra=영어 번역 줄 등
        if animate:
            # 자막 줄 등장/퇴장 페이드(부드러운 전환) — 모션그래픽 옵션.
            text = "{\\fad(120,80)}" + text
        # Layer 1: 박스(Layer 0, _emit_caption_box_events)가 켜져 있으면 그 위에 겹쳐 그려진다.
        events.append(f"Dialogue: 1,{start_t},{end_t},Caption,,0,0,0,,{text}")

    cap_center_x = width / 2 + caption_offset_x
    cap_edge_v = (height - caption_margin_v) if caption_alignment == 2 else caption_margin_v

    def _emit_box(line: CaptionLine, word_texts: list[str], wrap_after, size: int) -> None:
        if not caption_box:
            return
        wline = _warp_line(line)
        start_t = _ass_time(max(0.0, wline.start + sync_offset_sec))
        end_t = _ass_time(max(0.0, wline.end + sync_offset_sec))
        _emit_caption_box_events(
            events, word_texts, wrap_after, size, font_name,
            cap_center_x, caption_alignment, cap_edge_v, start_t, end_t,
            caption_box_color, caption_box_opacity, caption_box_radius,
            caption_box_width_pct, caption_box_height_pct, caption_box_offset_x, caption_box_offset_y,
        )

    # 사용자가 편집기에서 확정한 자막이 있으면 그것을 최우선으로 쓴다(재전사 결과 무시).
    # 시간도 선언된 값 그대로(WYSIWYG) — 참조 전사로 리듬을 빌리거나 무음 보정을 다시
    # 적용하지 않는다(그게 저장할 때마다 싱크가 흔들리던 구조적 원인, _lines_from_overrides 주석).
    if caption_overrides:
        # 전역 sync_offset(+0.25초, 유튜브 자동자막의 '상시 리드' 보정용)도 여기선 끈다 —
        # 편집 자막 시각은 정밀 인식/사용자 지정이라 이미 정확한데 그 위에 0.25초를 또
        # 더하면 전체가 미세하게 늦어진다("전체적으로 미세하게 안 맞는다" 실신고 원인).
        # 전체를 밀고 싶으면 편집기의 '전체 밀기' 버튼으로 명시적으로 조절한다.
        sync_offset_sec = 0.0
        # 이중언어(한글 아래 영어): bilingual_overrides가 caption_overrides와 같은 개수면
        # start 기준으로 짝지어, 같은 줄에 영어 번역을 작게 이어붙인다(사용자 요청 2026-09-05
        # "한글 아래 영어"). 개수가 안 맞으면(번역 누락 등) 안전하게 한국어만 낸다.
        en_by_start: dict[float, str] = {}
        if bilingual_overrides and len(bilingual_overrides) == len(caption_overrides):
            ko_sorted = sorted(caption_overrides, key=lambda o: float(o.get("start", 0)))
            en_sorted = sorted(bilingual_overrides, key=lambda o: float(o.get("start", 0)))
            en_by_start = {
                round(float(ko.get("start", 0)), 2): str(en.get("text", "")).strip()
                for ko, en in zip(ko_sorted, en_sorted)
            }
        lines = _lines_from_overrides(caption_overrides, clip_start)
        if keep_segments:
            lines = _apply_keep_to_lines(lines, keep_segments)
        lines = _clamp_lines_non_overlap(lines)
        # 크기는 클립 안에서 하나(줄마다 다르면 재생 중 글자가 커졌다 작아졌다 한다 —
        # 실신고 2026-09-06). 그 하나를 정하는 규칙: **사용자가 고른 크기를 먼저 지키고**,
        # 안 들어가는 줄은 2줄로 내린다. 2줄로도 안 되면 그때만 줄인다.
        # (예전엔 무조건 1줄이라, 크기를 아무리 키워도 가장 긴 줄이 폭에 닿는 순간부터
        #  전체가 그만큼 다시 줄어들어 "92 넘으면 더 안 커진다"가 됐다 — 실신고 2026-09-07.)
        usable_px = width - caption_margin_l - caption_margin_r - 24
        wrap_of = _make_wrap_planner(font_name, usable_px)
        # 자막은 무조건 1줄(2026-11-07 "왜 2줄씩 달아둔 게 있냐"): 폭을 넘는 줄은 \N으로 내리지 않고
        # 같은 분할점에서 시간 순서대로 이어 뜨는 1줄 조각으로 나눈다. 크기는 그대로 지켜진다.
        lines = _split_overwide_lines(lines, wrap_of, caption_size)

        ko_word_texts = [[_display_text(w.text) for w in line.words] for line in lines]
        uniform_ko_size = min(
            (wrap_of(wt, caption_size)[1] for wt in ko_word_texts), default=caption_size,
        )
        # 이중언어를 골랐는데 편집기에서 '영어 자막 만들기'를 미리 안 눌러 번역이 없으면
        # (사용자 신고 2026-09-08: "영어 자막 눌렀는데도 같이 안 나오네") 조용히 한국어만
        # 내지 않고, 지금 확정된 한국어 줄 그대로 여기서 즉석 번역한다.
        if not en_by_start and lines and (auto_translate_bilingual or auto_translate_en_only):
            try:
                from src.highlights import translate_captions_to_english

                auto_en = translate_captions_to_english(
                    [" ".join(wt) for wt in ko_word_texts], model=auto_translate_model,
                )
            except Exception:  # noqa: BLE001 - 번역 실패는 한국어 단독 자막으로 조용히 폴백
                auto_en = []
            if len(auto_en) == len(lines):
                en_by_start = {
                    round(lines[k].start + clip_start, 2): (auto_en[k] or "").strip()
                    for k in range(len(lines))
                }
        en_texts = [en_by_start.get(round(ln.start + clip_start, 2), "") for ln in lines]
        # 영어 완전 대체(caption_lang=="en"): 번역이 갖춰졌으면 한국어 대신 그 텍스트로
        # 굽는다 — 이중언어처럼 작은 두 번째 줄이 아니라 본문 자체를 바꾼다.
        if auto_translate_en_only and en_texts and all(en_texts):
            ko_word_texts = [t.split() for t in en_texts]
            uniform_ko_size = min(
                (wrap_of(wt, caption_size)[1] for wt in ko_word_texts), default=caption_size,
            )
            en_texts = ["" for _ in en_texts]
        # 영어 크기는 편집기에서 따로 정할 수 있다(0이면 확정된 한글 크기의 60%로 자동).
        # 45%는 너무 작다는 신고(2026-09-08)로 60%로 상향.
        base_en_size = caption_size_en_override or max(16, int(uniform_ko_size * 0.60))
        uniform_en_size = min(
            (
                wrap_of(_display_text(t).split(), base_en_size)[1]
                for t in en_texts if t
            ),
            default=base_en_size,
        )
        # 영어 줄 색: 영상 위 오버레이(찬양)는 밝은 회색, 흰 배경 카드형은 회색조 차콜.
        # (카드형에서 #F2F2F2를 쓰면 흰 바탕에 흰 글씨라 영어 자막이 아예 안 보였다.)
        en_color = "&H00A1958B&" if card_layout else "&H00F2F2F2&"

        for line, word_texts, en_text in zip(lines, ko_word_texts, en_texts):
            ko_size = uniform_ko_size
            wrap_after = wrap_of(word_texts, ko_size)[0]
            prefix = f"{{\\fs{ko_size}}}" if ko_size != caption_size else ""
            extra = ""
            if en_text:
                # 영어는 기본적으로 더 작게(한글의 45%) + 테두리 없이(bord0) — 레퍼런스 스타일
                # (사용자 요청 2026-09-05). 크기는 편집기에서 따로 지정할 수 있다(caption_size_en).
                en_disp = _display_text(en_text)
                en_toks = en_disp.split()
                en_cuts = wrap_of(en_toks, uniform_en_size)[0]
                if en_cuts:
                    bounds = [0, *en_cuts, len(en_toks)]
                    en_disp = "\\N".join(
                        " ".join(en_toks[bounds[i]:bounds[i + 1]]) for i in range(len(bounds) - 1)
                    )
                extra = (
                    f"\\N{{\\fs{uniform_en_size}\\c{en_color}\\bord0}}"
                    f"{en_disp}{{\\r}}"
                )
            _emit_box(line, word_texts, wrap_after, ko_size)
            _emit_line(line, extra_text=extra, prefix_text=prefix, wrap_after=wrap_after)
        return header + "\n".join(events) + "\n"

    rel_words = [Word(start=w.start - clip_start, end=w.end - clip_start, text=w.text) for w in clip_words]
    # 실제 오디오의 무음 구간 기준으로 단어 start를 교정해 "자막이 말보다 앞서 뜨는" 문제를
    # 잡는다. (voice_silences는 원본 타임라인 기준이라 무음 제거 리매핑 전에 적용해야 한다.)
    if voice_silences and not keep_segments:
        rel_words = _snap_word_starts_to_voice(rel_words, voice_silences)
    if keep_segments:
        rel_words = _pull_words_out_of_pause_cuts(rel_words, keep_segments, voice_silences)
        # 점프컷으로 들어낸 문장의 단어는 버린다(리매핑하면 경계에 몰려 번쩍 뜬다).
        rel_words = [w for w in rel_words if _in_keep(w.start, w.end, keep_segments) is not None]
    # 자막은 화면에 무조건 1줄: 사용 가능한 폭(픽셀)을 폰트 크기로 나눈 전각 단위 폭을
    # 상한으로 넘겨, 넘치는 줄은 아예 만들어지지 않게 한다(각 조각은 따로 순차 표시).
    usable_px = width - caption_margin_l - caption_margin_r - 24
    max_units = max(4.0, usable_px / max(1, caption_size))
    # 2026-10-27: 줄 묶기도 모델에 맡긴다(line_builder) — 휴리스틱(3단어+폭 상한)은 '생명이 / 되었잖아요',
    # '첫째는 죄로부터 / 구원이죠'처럼 주어·서술어를 갈라 "이게 최선이냐" 신고. 모델 실패·한도면 None →
    # 예전 경로(휴리스틱 + 1:1 텍스트 교정)로 그대로 폴백한다.
    # 점프컷 리매핑 **전**(원본 시간축)에 부른다: 리매핑하면 들어낸 구간의 쉼이 사라져 편집기 초안(절대초)과
    # 쉼 표시가 달라지고, 그러면 모델이 다른 줄을 내놓아 미리보기≠결과물이 된다(실측 2026-10-27).
    built = None
    if line_builder and rel_words:
        try:
            built = line_builder(rel_words, max_units, max_words_per_line)
        except Exception as exc:  # noqa: BLE001 - 모델 줄 묶기 실패는 휴리스틱으로
            print(f"[captions] 모델 줄 묶기 실패 → 휴리스틱: {exc}", flush=True)
            built = None
    if keep_segments:
        def _rm(t: float) -> float:
            return _remap_after_silence_removal(t, keep_segments)

        def _rm_words(ws: list[Word]) -> list[Word]:
            # 리매핑 후 순간적으로 start==end가 되는(무음 구간에 걸쳐있던) 단어는 아주 살짝 늘려서
            # 카라오케 \k 지속시간이 0이 되어 깨지는 걸 방지
            return [Word(start=_rm(w.start), end=max(_rm(w.end), _rm(w.start) + 0.05), text=w.text) for w in ws]

        rel_words = _rm_words(rel_words)
        if built is not None:
            built = [
                CaptionLine(start=_rm(ln.start), end=max(_rm(ln.end), _rm(ln.start) + 0.05), words=_rm_words(ln.words))
                for ln in built
            ]
    if built is not None:
        lines = _clamp_lines_non_overlap(built)
        text_fixer = None  # 교정은 줄 묶기와 한 번에 끝났다
    else:
        lines = _clamp_lines_non_overlap(
            chunk_words_into_lines(rel_words, max_words_per_line, max_units=max_units)
        )
    # 자동 교정(2026-09-29): 줄이 확정된 뒤 텍스트만 1:1로 바꾼다(시간 유지). 바뀐 줄은 글자 수 비례로
    # 단어 시각을 다시 나누고(편집 자막 경로와 같은 방식), 추임새만 남아 빈 줄이 된 것은 뺀다.
    if text_fixer and lines:
        try:
            fixed = list(text_fixer([" ".join(_display_text(w.text) for w in ln.words) for ln in lines]))
        except Exception:  # noqa: BLE001 - 교정 실패는 원문 그대로
            fixed = []
        if len(fixed) == len(lines):
            new_lines: list[CaptionLine] = []
            for ln, ft in zip(lines, fixed):
                ft = (ft or "").strip()
                orig = " ".join(_display_text(w.text) for w in ln.words)
                if not ft:
                    continue
                if ft != orig:
                    ln = CaptionLine(start=ln.start, end=ln.end, words=_distribute_by_chars(ft.split(), ln.start, ln.end))
                new_lines.append(ln)
            lines = new_lines
    # max_units는 글자 폭 근사치라 실측 폭으로 한 번 더 확인 — 넘치면 libass가 2줄로 랩핑하므로 조각낸다.
    if lines:
        lines = _split_overwide_lines(lines, _make_wrap_planner(font_name, usable_px), caption_size)

    # 편집기에서 한 번도 확정한 적 없는(caption_overrides가 비어 재전사 결과 그대로 굽는)
    # 클립도 '영어 자막'/이중언어를 고르면 그대로 나와야 한다(사용자 신고 2026-09-08). 이
    # 경로는 caption_overrides가 없어 위의 번역 캐시(bilingual_overrides)도 매길 대상이
    # 없으므로, 지금 막 확정된 한국어 줄을 그 자리에서 바로 번역한다.
    auto_en_texts: list[str] = []
    if lines and (auto_translate_bilingual or auto_translate_en_only):
        try:
            from src.highlights import translate_captions_to_english

            auto_en_texts = translate_captions_to_english(
                [" ".join(_display_text(w.text) for w in ln.words) for ln in lines],
                model=auto_translate_model,
            )
        except Exception:  # noqa: BLE001 - 번역 실패는 한국어 단독 자막으로 조용히 폴백
            auto_en_texts = []
        if len(auto_en_texts) != len(lines):
            auto_en_texts = []

    if auto_translate_en_only and auto_en_texts:
        # 완전 영어 대체: 시간(라인 구간)은 그대로 두고 내용만 영어로 바꿔 굽는다.
        lines = [
            CaptionLine(
                start=ln.start, end=ln.end,
                words=_distribute_by_chars((auto_en_texts[k] or ln.words[0].text).split(), ln.start, ln.end),
            )
            for k, ln in enumerate(lines)
        ]
        for line in lines:
            _emit_box(line, [_display_text(w.text) for w in line.words], None, caption_size)
            _emit_line(line)
        return header + "\n".join(events) + "\n"

    if auto_translate_bilingual and auto_en_texts:
        en_wrap_of = _make_wrap_planner(font_name, usable_px)
        en_color = "&H00A1958B&" if card_layout else "&H00F2F2F2&"
        base_en_size = caption_size_en_override or max(16, int(caption_size * 0.60))
        uniform_en_size = min(
            (en_wrap_of(_display_text(t).split(), base_en_size)[1] for t in auto_en_texts if t),
            default=base_en_size,
        )
        for line, en_text in zip(lines, auto_en_texts):
            word_texts = [_display_text(w.text) for w in line.words]
            extra = ""
            if en_text:
                en_disp = _display_text(en_text)
                en_toks = en_disp.split()
                en_cuts = en_wrap_of(en_toks, uniform_en_size)[0]
                if en_cuts:
                    bounds = [0, *en_cuts, len(en_toks)]
                    en_disp = "\\N".join(
                        " ".join(en_toks[bounds[i]:bounds[i + 1]]) for i in range(len(bounds) - 1)
                    )
                extra = f"\\N{{\\fs{uniform_en_size}\\c{en_color}\\bord0}}{en_disp}{{\\r}}"
            _emit_box(line, word_texts, None, caption_size)
            _emit_line(line, extra_text=extra)
        return header + "\n".join(events) + "\n"

    for line in lines:
        _emit_box(line, [_display_text(w.text) for w in line.words], None, caption_size)
        _emit_line(line)

    return header + "\n".join(events) + "\n"



def caption_usable_width_px(width: int, card_layout: bool) -> float:
    """자막이 한 줄로 들어갈 수 있는 폭(px). build_ass의 여백 계산과 같은 공식이어야 한다
    (카드형은 좌우 40px, 영상 위 오버레이는 좌우 15% — 쇼츠 우측 버튼 기둥 회피)."""
    base_margin_lr = 40 if card_layout else max(40, int(width * 0.15))
    return max(80.0, width - 2 * base_margin_lr - 24)


def split_outlier_lines(
    lines: list[dict], font_family: str, caption_size: int, usable_px: float,
    ratio: float = 1.6,
) -> list[dict]:
    """'유난히 긴 줄'만 앞뒤 조각으로 쪼갠 자막 목록을 돌려준다(다른 줄은 그대로).

    왜: 자막 크기는 클립 안에서 하나여야 하는데(사용자 확정), 그 크기는 '가장 긴 줄'이
    결정하므로 남들보다 훨씬 긴 줄 하나가 클립 전체를 작게 만든다. 그 한 줄만 나누면
    나머지는 제 크기를 지킨다. 반대로 모든 줄이 고르게 길면(가사처럼) 아무것도 안 쪼갠다
    — "정말 긴 것만 쪼개라, 이것저것 다 쪼개지 마라"(2026-09-06 실신고).

    판정: 폭이 (그 클립 줄들의 중앙값 × ratio)를 넘고 안전지대 폭도 넘는 줄. 조각 수는
    중앙값 대비 몇 배인지로 정하고, 조각 폭이 고르도록 단어 경계에서 나눈다. 시간은 글자
    수 비례(렌더의 카라오케 분배와 같은 규칙).
    """
    from src.fonts import measure_text_width_px

    if not lines:
        return lines
    texts = [str(l.get("text", "")).strip() for l in lines]
    widths = [measure_text_width_px(t, font_family, caption_size) or 0.0 for t in texts]
    if not any(widths):
        return lines  # 폰트 측정 불가 → 손대지 않는다
    ordered = sorted(w for w in widths if w > 0)
    med = ordered[len(ordered) // 2]
    out: list[dict] = []
    for ln, text, w in zip(lines, texts, widths):
        toks = text.split()
        if w <= max(usable_px, med * ratio) or len(toks) < 2:
            out.append(dict(ln))
            continue
        k = max(2, min(len(toks), int(round(w / max(med, 1.0)))))
        # 조각 폭이 고르게: 글자 수 기준 목표 구간에 가장 가까운 단어 경계에서 자른다.
        chars = [max(1, len(t)) for t in toks]
        total = sum(chars)
        cuts = [0]
        cum = 0
        for i, c in enumerate(chars[:-1]):
            cum += c
            target = total * len(cuts) / k
            if cum >= target and len(cuts) < k:
                cuts.append(i + 1)
        start, end = float(ln.get("start", 0)), float(ln.get("end", 0))
        span = max(0.1, end - start)
        for ci, i0 in enumerate(cuts):
            i1 = cuts[ci + 1] if ci + 1 < len(cuts) else len(toks)
            if i0 >= i1:
                continue
            a0 = sum(chars[:i0]) / total
            a1 = sum(chars[:i1]) / total
            out.append({
                "start": round(start + span * a0, 2) if ci else round(start, 2),
                "end": round(start + span * a1, 2) if i1 < len(toks) else round(end, 2),
                "text": " ".join(toks[i0:i1]),
            })
    return out

def build_ass_for_clip(
    segments: list[Segment],
    clip_start: float,
    clip_end: float,
    config_captions: dict,
    config_hook: dict,
    resolution: tuple[int, int],
    hook_text: str | None,
    card_layout: dict | None = None,
    keep_segments: list[tuple[float, float]] | None = None,
    title_offset_x: float = 0.0,
    title_offset_y: float = 0.0,
    caption_offset_x: float = 0.0,
    caption_offset_y: float = 0.0,
    caption_overrides: list | None = None,
    text_fixer=None,  # 줄 텍스트 목록 → 교정된 목록(1:1). 렌더 직전 추임새 제거·문맥 교정(src/caption_autofix)
    line_builder=None,  # 모델 줄 묶기+교정(src/caption_autofix.make_line_builder). None이면 휴리스틱+text_fixer
    font_style: dict | None = None,
    voice_silences: list[tuple[float, float]] | None = None,
    hook_speedup: tuple[float, float] | None = None,
    highlight_keywords: list[str] | None = None,
    bilingual_overrides: list | None = None,
    free_texts: list | None = None,
    auto_translate_bilingual: bool = False,
    auto_translate_en_only: bool = False,
    auto_translate_model: str = "",
) -> str:
    words = _collect_words_in_range(
        segments, clip_start, clip_end,
        strip_filler=config_captions.get("strip_filler", True),
        aggressive_filler=config_captions.get("aggressive_filler", False),
    )
    fs = font_style or {}
    return build_ass(
        clip_words=words,
        clip_start=clip_start,
        clip_end=clip_end,
        resolution=resolution,
        font_family=config_captions["font_family"],
        font_size=config_captions["font_size"],
        primary_color=config_captions["primary_color"],
        outline_color=config_captions["outline_color"],
        outline_width=config_captions.get("outline_width", 3),
        karaoke_highlight_color=config_captions["karaoke_highlight_color"],
        max_words_per_line=config_captions.get("max_words_per_line", 4),
        position=config_captions.get("position", "bottom"),
        safe_area_bottom_pct=config_captions.get("safe_area_bottom_pct", 0.2),
        safe_area_top_pct=config_captions.get("safe_area_top_pct", 0.1),
        template=config_captions.get("template", "karaoke"),
        hook_text=hook_text if config_hook.get("enabled") else None,
        hook_duration_sec=config_hook.get("duration_sec", 3),
        clip_duration=clip_end - clip_start,
        hook_always_on=config_hook.get("always_on", False),
        title_font_size=config_captions.get("title_font_size"),
        title_font_family=config_captions.get("title_font_family"),
        card_layout=card_layout,
        keep_segments=keep_segments,
        title_offset_x=title_offset_x,
        title_offset_y=title_offset_y,
        caption_offset_x=caption_offset_x,
        caption_offset_y=caption_offset_y,
        caption_overrides=caption_overrides,
        text_fixer=text_fixer,
        line_builder=line_builder,
        title_font_override=fs.get("title_font", ""),
        title_size_override=int(fs.get("title_size", 0) or 0),
        title_align=fs.get("title_align", ""),
        title_spacing=float(fs.get("title_spacing", 0) or 0),
        caption_font_override=fs.get("caption_font", ""),
        caption_size_override=int(fs.get("caption_size", 0) or 0),
        caption_size_en_override=int(fs.get("caption_size_en", 0) or 0),
        caption_align=fs.get("caption_align", ""),
        caption_spacing=float(fs.get("caption_spacing", 0) or 0),
        voice_silences=voice_silences,
        sync_offset_sec=float(config_captions.get("sync_offset_sec", 0.0) or 0.0),
        hook_speedup=hook_speedup,
        highlight_keywords=(
            highlight_keywords if config_captions.get("highlight_keywords_enabled", True) else None
        ),
        highlight_color=(
            config_captions.get("highlight_color", "&H0000E5FF")
            if config_captions.get("highlight_keywords_enabled", True) else ""
        ),
        animate=bool(config_captions.get("animate", False)),
        highlight_style=str(config_captions.get("highlight_style", "fill") or "fill"),
        bilingual_overrides=bilingual_overrides,
        free_texts=free_texts,
        caption_text_color=fs.get("caption_text_color", "") or "",
        caption_box=bool(fs.get("caption_box", False)),
        caption_box_color=fs.get("caption_box_color", "") or "#000000",
        caption_box_opacity=float(fs.get("caption_box_opacity", 0.55) or 0.55),
        caption_box_radius=float(fs.get("caption_box_radius", 40.0) or 40.0),
        caption_box_width_pct=float(fs.get("caption_box_width_pct", 28.0) or 28.0),
        caption_box_height_pct=float(fs.get("caption_box_height_pct", 28.0) or 28.0),
        caption_box_offset_x=float(fs.get("caption_box_offset_x", 0.0) or 0.0),
        caption_box_offset_y=float(fs.get("caption_box_offset_y", 0.0) or 0.0),
        caption_bold=bool(fs.get("caption_bold", True)),
        caption_italic=bool(fs.get("caption_italic", False)),
        caption_underline=bool(fs.get("caption_underline", False)),
        caption_text_opacity=float(fs.get("caption_text_opacity", 1.0) or 1.0),
        caption_outline_enabled=bool(fs.get("caption_outline_enabled", True)),
        caption_outline_color_override=fs.get("caption_outline_color", "") or "",
        caption_outline_width_override=float(fs.get("caption_outline_width", -1.0) if fs.get("caption_outline_width", -1.0) is not None else -1.0),
        caption_glow=bool(fs.get("caption_glow", False)),
        caption_glow_color=fs.get("caption_glow_color", "") or "",
        auto_translate_bilingual=auto_translate_bilingual,
        auto_translate_en_only=auto_translate_en_only,
        auto_translate_model=auto_translate_model,
    )
