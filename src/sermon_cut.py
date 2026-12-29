"""설교 하이라이트 선정 v2 — '문장 단위 + 명제 우선 2패스 + 결정론적 검증'.

2026-09-08 구조 개편 배경(사용자: "핵심을 걍 못 잡아내잖아"):
  1) 예전 단일 프롬프트는 25분 전사본 읽기·주제 찾기·초 단위 경계·7축 채점·제목·캡션·
     해시태그·키워드를 JSON 하나로 한 번에 시켰다 → 핵심 판단이 형식 채우기에 밀렸다.
  2) 모델이 보는 전사본이 유튜브 자동자막 '조각'이라 문장이 없었다 → hook/payoff를 조각
     중간에서 잡고, 펀치라인 직전에서 끊기는 사고가 구조적으로 반복됐다.
  3) 뽑힌 클립이 벤치마크 뼈대(설정→명제→착지)에 맞는지 아무도 검증하지 않았다.

이 모듈의 흐름:
  build_sentences()      단어 시각을 이용해 전사본을 '문장' 단위로 재조립(문장별 start/end).
  pass 1 (Opus)          명제 지도: 설교자가 한 문장으로 못 박은 핵심 문장(core)과 그 문장을
                         감싸는 컷(start/end 문장 번호)만 뽑는다. 채점·제목 없음, 사고는 전부 여기.
  verify_and_fix()       결정론적 검증·보정: 핵심 문장 포함, 끝이 미완(접속형/질문)이면 착지까지
                         확장, 첫 문장이 구조 표지("둘째,")면 제거, 길이 상한/하한, 중복 제거.
  pass 2 (Sonnet)        확정된 컷의 '실제 대사'만 보고 세부 축 채점·insight·캡션·키워드·제목 초안.
  최종 제목은 기존 refine_titles 별도 패스가 맡는다(main.py).
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field

from src.highlights import Clip, QuotaExceededError, _as_str_list, _invoke_claude_json
from src.scoring import VIRAL_WEIGHTS, _num, compute_scores
from src.transcribe import Transcript


# ---------------------------------------------------------------------------
# 1. 문장 재조립
# ---------------------------------------------------------------------------
@dataclass
class Sentence:
    idx: int
    start: float
    end: float
    text: str
    words: list = field(default_factory=list)  # [(start, end, text)] — 첫 단어 말버릇 트림용
    reaction: str = ""  # 이 문장 중/직후의 청중 반응("웃음", "박수") — 자동자막의 [웃음] 토큰에서


_NOISE_TOKEN = re.compile(r"^\[[^\]]*\]$|^>>$|^>>\S*$")  # [노래] [음악] [한숨] >> 등
# [노래]·[음악]도 반응으로 남긴다(2026-11-06 실측 1jRnbkxEOgI: 설교자가 "찬송가 64장, 한번 눌러 보세요" → 피아노 반주
# 25초 → "박수 박수"가 이 설교에서 제일 재미있는 순간인데, 전사에 글자가 없으니 모델이 '늘어지는 구간'으로 보고 skip).
_REACTION_TOKEN = re.compile(r"^\[(웃음|박수|환호|웃음소리|박수 소리|노래|음악|연주)\]$")
# 말이 끊긴 공백(초). 이 이상 비었고 바로 뒤에 박수·웃음·노래가 오면 '전사에 안 찍힌 공연·행동 순간'이다.
_PERFORMANCE_GAP_SEC = 6.0
_PERFORMANCE_FOLLOW_RE = re.compile(r"(박수|웃음|노래|연주|할렐루야)")
# 문장이 될 수 없는 꼬리(주어·목적어 조사로 끝남). 자동자막이 "베토벤은" 뒤에서 1.2초 쉬면 gap 규칙이 여기서 문장을
# 갈라 "인생 후반부에 청력을 잃었어요"처럼 주어 없는 문장이 생기고, 그 문장이 훅이 되면 "누구 얘기지?"가 된다.
_FRAGMENT_TAIL = re.compile(r"(은|는|이|가|께서|을|를|의|에게|한테)$")
_FRAGMENT_MAX_GAP_SEC = 4.0
_TERMINAL_PUNCT = re.compile(r"[.?!。]$")
# 마침표 없이도 문장이 끝났다고 볼 수 있는 종결어미(단어 끝). 자동자막은 마침표가 대체로 있지만
# 빠지는 곳이 있어, 긴 문장(12초/25단어 초과)에서만 이 규칙으로 보조 분할한다.
_FINAL_ENDING = re.compile(r"(습니다|ㅂ니다|입니다|니다|세요|어요|아요|해요|예요|이에요|거예요|네요|죠|지요|까|나요|잖아요|랍니다|습니까|십시오)$")
_MAX_SENT_SEC = 12.0
_MAX_SENT_WORDS = 25
_GAP_SPLIT_SEC = 1.2
_CLAUSE_SPLIT_SEC = 14.0     # 종결어미 없이 이만큼 이어지면 절 끝에서 끊는다
_CLAUSE_SPLIT_WORDS = 30
_CLAUSE_SPLIT_END = re.compile(r"(는데|은데|인데|니까|으니까|지만|면서|다가|더니|가지고|아서|어서|해서)$")
# 자동자막/whisper 단어 토큰에 마침표가 '가운데' 박힌 경우("돼.이", "아멘.에", "없습니다.에 에").
# 2026-09-18 실측(1GM): 이런 토큰이 14개인데 문장 분할이 토큰 '끝'의 구두점만 보니까 앞 문장과
# 뒤 문장이 한 문장으로 붙었다. 붙은 문장이 컷의 시작이 되면 "그래서 우리가 하나님의 마음을
# 가져야 돼. 이 지역에도 많은 영혼들이…"처럼 접속어로 시작하는 훅이 나온다(hook 3점 원인).
_GLUED_TOKEN = re.compile(r"^(.*?[.?!。])(\S+)$")


def _split_glued_token(start: float, end: float, text: str) -> list[tuple[float, float, str]]:
    """'돼.이' 같은 토큰을 '돼.' + '이'로 나누고 시각은 글자 수 비례로 배분한다."""
    m = _GLUED_TOKEN.match(text)
    if not m:
        return [(start, end, text)]
    head, tail = m.group(1), m.group(2)
    if not tail.strip() or len(head) < 2:
        return [(start, end, text)]
    if head[-2].isdigit() and tail[0].isdigit():  # "10.5" 같은 소수는 그대로
        return [(start, end, text)]
    total = max(1, len(head) + len(tail))
    mid = start + (end - start) * (len(head) / total)
    return [(start, mid, head)] + _split_glued_token(mid, end, tail)


def _split_long_at_clause(sentences: list[Sentence]) -> list[Sentence]:
    """종결어미 없이 늘어지는 문장(자동자막엔 마침표가 없다)을 절 끝(…는데/…니까)에서 나눈다 — 가운데에 가장 가까운 곳.

    2026-11-15 실측(nOUez83I-qY): "기도하고 가는 길에 … 독서실이 세 개가 있는데 독서실 앞에 어떤 남학생이 자기 노트
    정리한 것을 …"이 28초짜리 한 문장이라, 사연의 설정('독서실 앞 남학생의 노트')만 떼어 쓸 수가 없었다 — 통째로
    넣으면 90초, 빼면 누구 노트인지 모르는 채로 시작. 문장이 선정의 최소 단위이므로 단위를 줄인다."""
    out: list[Sentence] = []

    def _emit(ws: list, reaction: str = "") -> None:
        dur = max(w[1] for w in ws) - ws[0][0]
        if (dur > _CLAUSE_SPLIT_SEC or len(ws) > _CLAUSE_SPLIT_WORDS) and len(ws) >= 10:
            mid = ws[0][0] + dur / 2
            cands = [k for k in range(4, len(ws) - 4) if _CLAUSE_SPLIT_END.search(ws[k][2].rstrip(",."))]
            if cands:
                k = min(cands, key=lambda c: abs(ws[c][1] - mid))
                _emit(ws[: k + 1])
                _emit(ws[k + 1:], reaction)
                return
        out.append(Sentence(len(out), ws[0][0], max(w[1] for w in ws), " ".join(w[2] for w in ws).strip(), list(ws), reaction))

    for sent in sentences:
        if sent.words:
            ws = list(sent.words)
            k = _read_cue_tail_start(ws)
            if k is not None:
                _emit(ws[:k])
                _emit(ws[k:], sent.reaction)
            else:
                _emit(ws, sent.reaction)
        else:
            out.append(Sentence(len(out), sent.start, sent.end, sent.text, [], sent.reaction))
    return out


_CUE_TAIL = re.compile(r"^(?:\S*\d+\s*절\S*\s+)*(?:다\s*같이|우리\s*같이|같이|함께)\s*(?:합독|봉독|읽)")


def _read_cue_tail_start(ws: list) -> int | None:
    """문장 뒤쪽에 붙은 낭독 유도("… 망하는 사람이 5절과 6절 다 같이 합독해 보시겠어")가 시작하는 단어 위치.
    2026-11-17 실측(ZxqNWy2N6FY): 나열 표지·교훈 제목과 낭독 유도가 한 문장이라 떼어 낼 수 없었고, 그 편이
    "…합독해 보시겠어"로 시작했다. 앞에 4단어 이상 남고 유도 꼬리가 8단어 이하일 때만 나눈다."""
    n = len(ws)
    for k in range(4, n - 1):
        if n - k > 8:
            continue
        if _CUE_TAIL.match(" ".join(w[2] for w in ws[k:])):
            return k
    return None


def build_sentences(transcript: Transcript) -> list[Sentence]:
    """단어 시각으로 전사본을 문장 단위로 재조립한다.

    분할 규칙(우선순위): 문장 부호(. ? !) → 단어 사이 1.2초 이상 침묵 → 너무 길면 종결어미.
    단어 시각이 없는 세그먼트는 세그먼트 텍스트를 한 덩어리로 쓴다."""
    words: list[tuple[float, float, str]] = []
    reactions: list[tuple[float, str]] = []
    for seg in transcript.segments:
        if seg.words:
            for w in seg.words:
                t = (w.text or "").replace(">>", "").strip()
                if not t:
                    continue
                if _NOISE_TOKEN.match(t):
                    # 청중 반응([웃음]·[박수])은 잡음이 아니라 '장면이 먹혔다'는 실측 신호다 — 시각을 기억해 두었다가
                    # 그 문장에 표식으로 붙인다(벤치마크 상위 클립 자막에도 [웃음]이 찍혀 있음). [음악]·[노래]·[한숨]은 버린다.
                    if _REACTION_TOKEN.match(t):
                        reactions.append((float(w.start), t.strip("[]")))
                    continue
                words.extend(_split_glued_token(float(w.start), float(w.end), t))
        else:
            t = (seg.text or "").strip()
            if t:
                words.append((float(seg.start), float(seg.end), t))

    sentences: list[Sentence] = []
    cur: list[tuple[float, float, str]] = []

    def _flush() -> None:
        nonlocal cur
        if not cur:
            return
        text = " ".join(w[2] for w in cur).strip()
        if text:
            sentences.append(Sentence(len(sentences), cur[0][0], max(w[1] for w in cur), text, list(cur)))
        cur = []

    for i, (ws, we, wt) in enumerate(words):
        if cur:
            gap = ws - cur[-1][1]
            if gap >= _GAP_SPLIT_SEC:
                last = re.sub(r"[.,!?]+$", "", cur[-1][2])
                # 조사로 끝난 조각("베토벤은", "그 말씀을")은 아직 문장이 아니다 — 짧은 쉼이면 이어 붙인다.
                if not (_FRAGMENT_TAIL.search(last) and len(last) >= 2 and gap < _FRAGMENT_MAX_GAP_SEC
                        and not _TERMINAL_PUNCT.search(cur[-1][2])):
                    _flush()
        cur.append((ws, we, wt))
        if _TERMINAL_PUNCT.search(wt):
            _flush()
            continue
        # 마침표 없는 긴 문장 보조 분할
        if (we - cur[0][0] > _MAX_SENT_SEC or len(cur) > _MAX_SENT_WORDS) and _FINAL_ENDING.search(
            wt.rstrip(",")
        ):
            _flush()
    _flush()
    sentences = _split_long_at_clause(sentences)
    # 청중 반응을 그 시각을 품은(또는 직전) 문장에 표식으로 붙인다(텍스트는 건드리지 않음 — 형식 출력에서만 보임).
    for t, label in reactions:
        target = None
        for sent in sentences:
            if sent.start <= t:
                target = sent
            else:
                break
        if target is not None:
            target.reaction = label
    return sentences


# 첫 문장 맨 앞의 말버릇·추임새 단어("그래서", "그니까", "근데", "어", "자", "예"). 문장이 최소 단위라
# "그래서 베드로가 … 쿠오바디스 영화의 한 장면에 보면 …"처럼 설정이 든 긴 문장은 통째로 버릴 수 없다 →
# 단어 시각을 이용해 그 단어(0.2~0.5초)만 잘라내고 다음 단어부터 클립을 시작한다(2026-09-18, 실측 1GM).
_LEAD_TRIM_WORDS = {
    "그래서", "그러니까", "그니까", "그런데", "근데", "그리고", "그러나", "그러면", "그럼", "그래도", "그래가지고",
    "자", "어", "응", "음", "에", "아", "예", "네", "그", "저", "이제", "또", "뭐", "인제",
    # 2026-09-22 실측(zvsOYhjdmks): 훅이 "이렇게 연수원 가면서 …"로 시작해 '이렇게'가 앞 이야기를 가리켰다.
    # 클립 첫 문장 맨 앞에 오는 이 부사는 언제나 앞 문맥을 가리키는 되받이라 잘라내는 게 맞다.
    "이렇게", "그렇게", "저렇게",
}
_LEAD_TRIM_MAX_WORDS = 2


def trim_lead_words(sent: Sentence) -> tuple[float, str]:
    """문장 앞의 말버릇 단어를 떼고 (실제 시작 시각, 남은 텍스트)를 돌려준다. 못 떼면 원래 값."""
    ws = list(sent.words)
    if len(ws) < 4:
        return sent.start, sent.text
    k = 0
    while k < _LEAD_TRIM_MAX_WORDS and k < len(ws) - 3 and re.sub(r"[.,!?]+$", "", ws[k][2]) in _LEAD_TRIM_WORDS:
        k += 1
    if k == 0:
        return sent.start, sent.text
    return ws[k][0], " ".join(w[2] for w in ws[k:]).strip()


def _fmt_ts(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"


# 사람들이 실제로 묻는 생활 질문의 표지어(2026-11-06). 해설 블록 사이에 묻힌 "부모가 자식을 버리지 않잖아요…
# 머리가 크니까 말을 안 들어서 그렇지 기도를 많이 해야"(16:07~17:23)를 모델이 '본문 해설'로 묶어 버린 실측 →
# 문장 목록에 표식을 붙여 1단계에서 반드시 검토하게 한다. 표식은 힌트일 뿐 선정은 여전히 모델이 한다.
_UNIVERSAL_TOPICS: list[tuple[str, re.Pattern]] = [
    ("자녀", re.compile(r"(자녀|자식|아들|딸|아이들|애들|부모|엄마|아빠)")),
    ("부부", re.compile(r"(남편|아내|부부|이혼|결혼|신혼)")),
    ("돈", re.compile(r"(가난|돈이|돈을|돈도|빚|월급|사업|망했|부자)")),
    ("건강", re.compile(r"(병들|병이|아프|아팠|암에|건강|수술|우울|불안)")),
    ("직장", re.compile(r"(직장|회사|사장|상사|실직|퇴직)")),
    ("기도", re.compile(r"(기도해도|기도했는데|응답|기도가 안)")),
    ("외로움", re.compile(r"(외로|혼자|고독|버림)")),
]
_UNIVERSAL_MAX_MARKS = 40


def performance_gaps(sentences: list[Sentence]) -> set[int]:
    """'전사에 안 찍힌 공연·행동 순간' 직후 문장 번호 집합: 앞 문장과 _PERFORMANCE_GAP_SEC 이상 비었고,
    그 문장(또는 바로 앞 문장)에 박수·웃음·노래 반응/표현이 있는 곳. 이 공백은 컷 안에 있으면 절대 들어내지 않는다."""
    out: set[int] = set()
    for pos in range(1, len(sentences)):  # 부분 목록(정밀 패스 창)에도 쓰이므로 위치가 아니라 문장 번호(idx)로 돌려준다
        cur, prev = sentences[pos], sentences[pos - 1]
        gap = cur.start - prev.end
        if gap < _PERFORMANCE_GAP_SEC:
            continue
        around = f"{cur.reaction} {cur.text} {prev.reaction}"
        if _PERFORMANCE_FOLLOW_RE.search(around):
            out.add(cur.idx)
    return out


def _universal_marks(sentences: list[Sentence]) -> dict[int, str]:
    marks: dict[int, str] = {}
    for s in sentences:
        hits = [name for name, rx in _UNIVERSAL_TOPICS if rx.search(s.text)]
        if hits:
            marks[s.idx] = "·".join(hits[:2])
    if len(marks) > _UNIVERSAL_MAX_MARKS:
        # 너무 많으면 표식이 잡음이 된다 — 두 주제 이상 겹친 문장만 남긴다.
        marks = {k: v for k, v in marks.items() if "·" in v}
    return marks


def format_sentences(sentences: list[Sentence]) -> str:
    gaps = performance_gaps(sentences)
    marks = _universal_marks(sentences)
    lines: list[str] = []
    for pos, s in enumerate(sentences):
        if s.idx in gaps and pos > 0:
            gap = s.start - sentences[pos - 1].end
            lines.append(f"   ⏸ [말 없음 {gap:.0f}초 — 전사에 안 찍힌 연주·노래·행동 순간. 바로 뒤 반응이 증거. 절대 skip 금지]")
        tail = ""
        if s.reaction:
            tail += f"  ← [청중 {s.reaction}]"
        if s.idx in marks:
            tail += f"  ← [보편: {marks[s.idx]}]"
        lines.append(f"S{s.idx} [{_fmt_ts(s.start)}] {s.text}{tail}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. 1차 패스 — '쇼츠 요소' 지도 + 컷 (문장 번호로만 경계 지정, 점프컷 포함)
# ---------------------------------------------------------------------------
BENCHMARK_BLOCK = """## 벤치마크 — 잘 되는 교회 쇼츠 채널의 조회수 상위 클립 실측
상위 클립의 공통 뼈대: **구체(장면·실화·대사·숫자·질문)로 시작** → 설교자가 한 문장으로 못 박은 **명제가 착지**
(명제 재선언·반전의 한마디·"~줄로 믿습니다")에서 딱 끊는다. 실제 예(조회수·길이):
- 「담임목사의 군생활 꿀팁」(1만, 64초, 재미): 이등병 때 "야 김하나, 에프킬라 뿌려" 재연 → "필수 요소는 소리가 아닙니다"
  → 착지 "신의 필수 조건은 하나님의 능력입니다."
- 「목사님의 해외 출국 전 장바구니」(6.9천, 76초, 뜨끔): "저도 해외를 가게 되니까 자꾸 뭘 찾게 되냐면요" → 목베개 7개
  자학 유머 → 착지 "우리는 다 갖고 있어도 뭔가를 더 원합니다 … 하나님께서 이것을 원하시느냐."
- 「엄마는 교회 가자 vs 안 가겠다는 아들」(6.2천, 68초, 뜨끔): 소파 대사 재연 → 착지 "사람은 그렇게 쉽게 변화되지 않습니다."
- 「딱 맞아떨어지면 무조건 하나님의 뜻일까?」(채널 1위, 153초, 교훈): 목사 간증 단골 레퍼토리(쌀독 긁는 소리) 재연 →
  반전 "딱 맞아떨어진다고 다 하나님의 뜻은 아닙니다" → 끝 "성도의 기준은 상황이 아닙니다." 이야기가 온전하면 길어도 터진다.
- 「아무것도 보이지 않을 때」(69초, 위로): "내가 지금 어려운 상황인데 내 옆에 도와줄 사람이 하나도 없고…" → 요나 이야기를
  압축 → 끝 "지금 보이지 않는다고 해서 없다는 말이 아닙니다 … 반드시 있을 줄로 믿습니다."
- 「교회 사는 딸에게 부모가 하는 잔소리」(4.5천, 감동 간증): "새벽에 들어가도 엄마 아빠는 주무시고 계셨어요 … '네가 가봤자
  교회고 만나봤자 교회 친구인데'."
- 「규칙보다 구원이 먼저입니다」(59초, 교훈): "규칙이 신앙을 지배하면 안 됩니다. 은혜가 우리를 붙잡아야 합니다." → 십계명은
  구원 뒤에 주신 것 → 끝 "좀 부족해도 연약해도 완벽하지 않아도 … 계명을 주신 줄로 믿습니다."
**아래(1천~2천)**: "참된 자유는 그리스도만 주십니다", "우리가 먼저 하나님을 사랑한 게 아닙니다" — 문장은 옳고 단호하지만
구체가 없고 시청자 자신의 상황이 안 떠오르는 **선언만 있는 클립**.
공통점: (1) 시청자는 **성경을 모르는 일반 대중까지** 포함한다 — 위 상위 클립은 전부 성경 지식 없이도 자기 얘기로
들린다(군생활·장바구니·엄마와 아들·부모 잔소리). 성경 인물 이야기(베드로가 어디로 갔다, 요나가 도망쳤다)가 주된
내용인 클립은 교인 밖에서는 공감을 못 얻는다. 첫 문장은 인물 소개·본문 설명·연도·지명 나열이 아니라 **상황/대사/질문/직격**이다. (2) 한 클립 = 한 감정·한 명제. (3) 끝은 가장
힘 있는 문장에서 딱 끊는다. (4) 40~60초가 주류, 온전한 이야기면 90초까지 괜찮다. (5) 위 상위 클립은 재미만이 아니다 —
뜨끔·교훈·위로·감동이 골고루 있고, 공통점은 **구체가 있고 시청자가 자기 얘기로 느낀다**는 것이다.

### 2026-10 추가 실측 — 여러 채널(잘잘법·갓피플·유기성·김동호·만나·우리들) **좋아요 1만~3.3만** 쇼츠 12개 해부
- **첫 문장(훅)**: 상위 12개 중 7개가 **공감 고백·호명·도발**로 시작했고, 하위 채널(좋아요 수백) 클립은 3/3이 **명제 선언**으로
  시작했다. 실제 첫 문장: "고통 중에 기도도 안 나와요, 저는."(좋아요 3.3만) / "힘 빠져 있는 분들, 잘 들으세요."(3.1만) /
  "많은 부모들이 문제를 양성해요. 부모들이 폼이 나빠요."(0.9만) / "예수 믿어라, 교회 가야 돼… 그런다고 애들이 예수를 믿냐." /
  "중국 동포 한 분이 찾아오셨어요… 목사님에게는 성령의 능력이 없는 것 같다."(1.6만). 반대로 "하나님께서 잘못을 보여주시는 건
  기도하게 하기 위함입니다"처럼 옳은 명제로 시작한 클립은 조회수 1~2만에 그쳤다.
- **소재**: 좋아요 상위에는 **설교자 본인의 실패·굴욕·고백**이 반복된다(성도에게 "능력이 없는 것 같다"는 말을 들은 목사,
  원로목사에게 혼난 담임목사, "제가 우울증이 있잖아요", 암 투병 고백, 예배 후 이유 모를 불안). 그리고 **사람들이 실제로
  묻는 질문에 답하는 대목**(기도가 안 나올 때·응답 없는 기도·불안·자녀가 말을 안 들을 때·부부싸움·교회에 실망했을 때)이
  성경 해설보다 압도적으로 위다.
- **끝맺음**: 상위 9개 중 축복 선언("축복합니다"·"되시기를")·아멘으로 끝난 것은 **0개**. 펀치·명제 재선언·인용 한마디에서
  끊거나(7개) 찬양/BGM으로 받았다(2개). 축복 공식으로 끝난 클립은 전부 하위 채널이었다. → 착지 명제 뒤에 붙는 축복 꼬리는 넣지 마라.
- **길이**: 17개 중 15개가 44~60초(중앙값 55초). 다만 위로형 장문(90~180초)도 유기성 채널에서는 통했다 — 온전하면 길어도 된다.
- 내레이션·전체 화면 텍스트 카드는 상위권에 **0개**. 터지는 차이는 편집 기교가 아니라 **훅 문장·소재 선정·제목**에서 났다.

### 2026-11 추가 실측 — **좋아요 1만 개 이상** 설교 쇼츠 58개(조회 25만~144만, 7개 채널) 자막 전수 대조
- **주류는 장면 재연이 아니라 '시청자에게 직접 건네는 처방'이다.** 본인·가족 실화는 10개 안팎, 웃음·박수 표기는 0/58.
  나머지 대부분은 설교자가 "여러분"에게 곧바로 말하는 30~60초 한 호흡이고, 아래 네 가지가 되풀이해 나온다:
  (a) **통념 뒤집기**: "예수님이 열두 제자 데리고 성경 공부하셨다고 생각하십니까? 같이 사셨어요"(좋아요 3.8만),
      "기도는 눈 감고 해야 된다고 생각하는데 … 눈을 뜨고 기도하는 삶"(2.3만), "교회 봉사, 기쁘지 않으면 그만둬야 돼요"(1.8만).
  (b) **오늘 당장 할 수 있는 구체 처방**: "기도가 안 되면 시편을 하루에 다섯 편씩 읽으십시오", "운전하면서도 기도해야 됩니다",
      "이런 교회는 절대 가지 마세요 — 건물 자랑하는 교회, 목사가 제 입으로 유명하다는 교회"(2.4만).
      "미운 생각이 드는 사람은 기도하라고 준 사인이에요. 그 사람이 불쌍해질 때까지 기도하세요"(1.2만).
  (c) **비유 한 방**(그 문장만 떼어도 뜻이 서는 한 줄): "두려움과 싸우는 게 아니에요. 물을 채우면 공기는 빠져나갑니다"(1.8만),
      "하나님은 자판기가 아닙니다", "자랑은 복음의 반대말이고요", "힘들게 하는 사람은 나를 깎느라 그 사람이 고생하는 거예요"(2.2만).
  (d) **따라 할 수 있는 기도문 시범**: "하나님, 오늘 제 발을 가지세요. 제 혀를 가지세요"(2.1만), "이 작은 선택을 통해서도
      주의 영광 가리지 않게 하여 주옵소서"(2.8만).
- **길이**: 58개 중 51개가 60초 이내(중앙값 57초). 60초를 넘긴 7개의 좋아요율은 2.2%로 60초 이내(3.5%)보다 낮다.
  우리 채널 실측도 같다 — **같은 소재**("40여 명이 1,600년에 걸쳐 쓴 성경")가 다른 채널의 56초 직설 클립으로는 126만 회,
  우리의 129초 클립("두 번째는 성경이 하나님의 감동으로 된 거예요"로 시작해 해설을 다 담음)으로는 154회였다.
- **밀도**: 51/58이 첫 0.5초 안에 말이 시작되고, 46/58은 2.5초 넘는 쉼이 한 번도 없다. 말 밀도 중앙값은 초당 6.2자.
- **끝**: 축복·아멘으로 끝난 것은 4/58. 나머지는 처방·비유·반전의 한 줄에서 끊었다."""


def build_thesis_cut_prompt(
    sentences: list[Sentence],
    video_duration_sec: float,
    min_clips: int,
    max_clips: int,
    extra_block: str = "",
    hard_max_sec: float = 90.0,
    max_span_sec: float = 180.0,
) -> str:
    extra = f"\n{extra_block}\n" if extra_block else ""
    return f"""너는 조회수가 잘 나오는 교회 쇼츠 채널의 수석 편집자다. 아래는 {video_duration_sec/60:.0f}분 설교를
**문장 단위**로 정리한 전사본이다(각 줄 = 문장 하나, 앞의 S번호가 문장 번호, [분:초]는 시작 시각).
이번 작업은 딱 하나다: **이 설교에서 쇼츠로 떴을 때 사람이 멈춰 보게 되는 '쇼츠 요소'가 있는 대목을 전부 찾고, 대목마다
컷(시작·끝 문장 번호, 필요하면 중간에 들어낼 문장)을 정하는 것.** 채점·제목·캡션은 다른 단계가 한다.
사고는 전부 "어느 대목이 시청자에게 실제 반응(웃음·뭉클·찔림·위로·'아, 그래서였구나')을 일으키는가"에 써라.

{BENCHMARK_BLOCK}

## 1단계 — 쇼츠 요소 지도
설교 전체를 읽고 아래 다섯 요소가 있는 대목을 **빠짐없이** 나열하라. 다섯 요소는 동등하다 — 재미만 찾지 마라.
- **재미**: 유머·자학·흉내·대사 재연(전사에 [웃음]이 있으면 그 직전 문장들이 핵심).
  전사본의 `⏸ [말 없음 N초 …]` 줄은 설교자가 **피아노를 치거나 노래하거나 몸으로 뭔가 한 순간**이다(글자가 없을 뿐
  영상엔 다 있다). 바로 뒤에 "박수"·[웃음]·[노래]가 오면 그 공백과 앞뒤 문장이 그 컷의 하이라이트다 — 컷 안에 넣고
  skip으로 절대 들어내지 마라(실측: "찬송가 64장, 한번 눌러 보세요" → 피아노 25초 → "박수 박수"를 통째로 들어냈다).
- **감동**: 실화·간증·희생·눈물겨운 헌신, 구체 숫자·고유명사·대사가 있는 이야기("식권밖에 없어요", "보증금 가져왔어요").
- **뜨끔**: 시청자 자신의 삶을 정면으로 찌르는 직격·질문("인생의 연조가 저절로 깊어지는 건 아니지 않습니까?").
- **교훈(통찰)**: 뻔한 권면이 아니라 **관점을 뒤집는 한마디**("딱 맞아떨어진다고 다 하나님의 뜻은 아닙니다", "교회를
  다시 지어라 → 알고 보니 지역 사람들에게 물어보라"). 판별: 듣고 나서 "아 그렇구나"가 아니라 "아, 그래서였구나 / 내가
  거꾸로 알고 있었네"가 생기는가. 교회 안 다니는 사람이 들어도 자기 삶에 적용되는 **일반적인 교훈**이 가장 좋다.
- **위로**: 지금 힘든 사람에게 그대로 들려주고 싶은 한 대목("지금 보이지 않는다고 없는 게 아닙니다").
요소마다 그 대목이 **착지하는 명제 문장**(설교자가 한 문장으로 못 박은 결론, 없으면 펀치라인)을 짝지어라.
장면(재연·실화)이 없어도 명제가 위 판별을 통과하면 후보다. 반대로 문장이 단호해도 **감정·갈등·적용이 없는 용어
정의/분류/본문 해설**("환상과 꿈의 차이는…")은 요소가 아니다 — 시청자가 "그렇군" 하고 넘긴다.
25~40분 설교면 보통 6~12개다. 4개 미만이면 못 찾은 것이니 본문 해설 사이에 툭 튀어나온 일상 언어·숫자·대사·질문·
반전을 다시 훑어라. 한 대목에 요소가 둘 이상이면(감동+교훈) 더 강한 쪽을 appeal로 적어라.
**가산 소재 3가지(2026-10·11 실측, 좋아요 상위에 반복됨)** — 다섯 요소 중 무엇이든 아래가 들어 있으면 우선 후보다:
- **직설 처방 대목**(2026-11 실측, 좋아요 1만+ 58개의 주류): 설교자가 예화 없이 "여러분"에게 곧바로 말하면서 통념을
  뒤집고("~라고 생각하는데, 아닙니다"), 오늘 할 수 있는 행동을 주고("~하지 마세요/이렇게 기도하세요"), 비유 한 줄로 못
  박는 30~60초. 장면이 없다는 이유로 버리지 마라 — 판별은 "그 한 줄만 떼어 남에게 보내고 싶은가"다. appeal은 교훈 또는 뜨끔.
  본문 해설이 길게 깔린 뒤에 나오면 **해설은 빼고 처방이 시작되는 문장부터** 잡아라(위 129초 vs 56초 실측).
- **설교자 본인의 실패·굴욕·고백**("저도 기도가 안 나와요", "성도가 저더러 능력이 없답니다", "제가 우울증이 있잖아요").
  성경 인물이나 남의 간증보다 설교자 자신의 '나도 그렇다'가 훨씬 세다.
- **사람들이 실제로 묻는 질문에 답하는 대목**: 기도가 안 나올 때·응답 없는 기도·불안·자녀가 말을 안 들을 때·부부·
  교회에 실망했을 때·착한 사람의 고난. 설교자가 그 질문을 입에 올리고 답하면, 그 질문 문장이 훅이다.
  전사본에 `[보편: 자녀]`처럼 표식이 붙은 문장은 **본문 해설 사이에 묻혀 있어도 반드시 후보로 검토**하라. 해설 블록
  전체가 아니라 생활 적용 문장들만 떼어 컷으로 잡는다(실측 누락: 거듭남 해설 한가운데의 "부모가 자식을 버리지
  않잖아요… 머리가 크니까 자식들이 말을 안 들어서 그렇지, 기도를 많이 해야… 육의 생명을 줬으니 영적 생명도 줘야").

## 2단계 — 대목마다 컷 잡기 (문장 번호로)
- core: 착지하는 명제 문장 번호(없으면 펀치라인). 반드시 start~end 안에 있어야 한다.
- start = **훅 문장**: 시청자가 첫 3초에 듣는 문장이다. 상황 제시·대사의 첫 줄·질문·직격·반전 예고·**설교자의 고백**("저도 ~가
  안 돼요")·**시청자 호명**("~한 분들 잘 들으세요") 중 하나여야 한다. 옳은 명제 선언("~입니다")으로 시작하는 건 마지막 수단이다.
  **훅으로 금지**: 연도·지명·인명이 **셋 이상 나열**되는 문장("2006년 12월에 성전 부지를 매입하고 2008년에…", "복음을 들고
  태평양을 건너 대서양을 건너…"), "오늘 본문은", 30단어 넘는 긴 문장, 앞 문맥을 전제하는 "그래서/이것도/둘째," 시작.
  그런 문장은 **그 뒤의 첫 구체 문장으로 옮겨라** — 예: "2006년 12월에…" 대신 바로 뒤의 "전도하면 될 거라고 생각했어요."
  **단, 주어를 세우는 한 문장은 금지가 아니라 필수다.** 질문·반전 훅이 가리키는 사람·사물("베토벤", "그 말씀", "18년 전에 산
  땅")이 바로 앞 문장에서 소개되면 **그 문장부터** 시작하라. 실측 실패: "천재 음악가 베토벤은 청력을 잃었어요 → 음악가가 귀가
  안 들린다는 건 얼마나 절망적입니까?"에서 뒤 질문만 떼어 누구 얘기인지 모르는 훅이 됐고, "18년 전 제가 이 교회 땅을 사
  놓고…"를 빼고 "그래서 그 말씀을 붙들고"로 시작해 무슨 말씀인지 모르는 훅이 됐다. "18년 전", "시편 18편"은 나열이 아니라
  설정이다. 설정이 길면(3문장 이상) 뒤쪽 구체 문장으로 옮기되 주어 문장 하나는 남겨라.
- end: 명제가 **착지**하는 가장 힘 있는 문장 — 펀치라인·명제 재선언·반전의 한마디·인용할 만한 한 줄("~줄로 믿습니다"는
  그 안에 명제가 들어 있을 때만). **"축복합니다/축원합니다/~되시기를/아멘" 같은 축복 공식은 끝으로 고르지 말고 그 앞 문장에서
  끊어라**(2026-10 실측: 좋아요 상위 9개 중 축복으로 끝난 것 0개, 축복 끝은 하위 채널에만).
  그 문장을 읽고 "그래서?"가 떠오르면 미완이다 — 결론이 나온 문장까지 포함하라. 착지 뒤의 "자, 그러면", "다음으로",
  부연은 절대 넣지 마라. 예화만 있고 적용이 없는 곳에서 끝내지 마라.
- **skip(점프컷) — 재미없는 부분을 도려내는 핵심 기능**: 잘 되는 채널의 상위 쇼츠를 원본 설교와 대조해 보면
  18/26개가 이렇게 만들어졌다. 원본 80~520초에서 **중간을 여러 군데 들어내** 60초 안팎으로 압축한다(남기는 비율
  중앙값 66%, 이음새는 한 클립에 1~7곳). 단 **안 빼도 60초 안에 들면 추임새("응.", "어.") 말고는 빼지 마라** —
  길이가 넘칠 때 줄이는 도구다(실측 실패: 59초짜리에서 착지의 근거 문장을 '부연'으로 빼 버림). 빼야 할 것: 같은 말 반복, 곁길·부연("이거는 사실 ~만이 목적이 아니라"), 슬라이드 넘기기,
  수치·연도 나열, 늘어지는 설명. 남길 것: 상황 제시 → 대사·장면 → 반전 → 착지 명제.
  **절대 조건은 '누가 봐도 짜깁기한 티가 나지 않고, 의미·맥락이 자연스럽게 이어질 것'이다.** 실측으로 확인된 기준:
   (1) skip 바로 **앞 문장은 말이 끝난 문장**이어야 한다(쉼표·"~하는데"로 끝나면 안 됨). 실제 이음새 39곳 전부가 지켰다.
   (2) 이어붙인 **뒤 문장이 가리키는 대상이 남은 내용 안에 있어야** 한다. "그 사장님이…"라고 이어지는데 사장님이
       소개된 문장을 빼 버리면 안 된다. 이게 '어색한 짜깁기'의 진짜 원인이다.
   (3) 뒤 문장이 "그런데/근데/그래서"로 시작하는 건 **괜찮다** — 실제 이음새의 21%가 그 모양이고 자연스럽다.
       다만 "둘째,/세 번째로"처럼 앞 항목을 전제하는 순서 표지로 이어지면 안 된다.
   (4) 대사·반전은 앞뒤를 붙여서 통으로 남겨라. 빼면 웃음이나 반전이 죽는다.
   (5) **장면의 구체(누가 무엇을 어떻게 했다·숫자·대사)는 재미 그 자체라 빼지 마라.** 빼는 건 해설·반복·곁길이다.
       네가 scene·why에 적은 내용이 들어 있는 문장은 절대 빼면 안 된다(실측 실패: why에 "직접 요리해 먹는다"를 적어
       놓고 "시장 봐서 요리를 직접 합니다"를 뺐다). 착지를 떠받치는 약속·은혜 선언("회개하는 자를 받아 주신다")도
       부연이 아니다. 그래도 길면 해설 쪽(종교적 의미 풀이, 같은 말 되풀이)을 빼라.
   (6) 줄일 때 **가장 먼저 빼는 것은 성경 인물 이야기의 세부**(○○가 어디로 가서 무엇을 했다는 행적, 본문 낭독,
       시대 배경)다 — 시청자는 성경을 모르는 일반 대중이라 그 세부는 남의 옛날이야기다(사용자 지시). 인물이 한 문장
       근거로만 스치는 건 두되, 행적을 따라가는 여러 문장은 통째로 들어내고 그 뒤의 적용·대사·착지를 남겨라.
       반대로 **핵심(core)과 그 착지, 반전 대사는 절대 skip 안에 넣지 마라** — 실측에서 핵심을 건너뛴 컷이 나왔다.
   (7) **`⏸ [말 없음 …]` 공백과 그 앞뒤 문장은 절대 skip 안에 넣지 마라**(연주·노래·행동 순간, 위 '재미' 참조).
   (8) 들어낸 뒤 남는 문장들을 **처음부터 끝까지 이어 읽어 보라**. 한 군데라도 "뭐가?/누가?/왜 갑자기?"가 생기면 그 skip은
       버려라. 사용자 기준: 재미없는 부분이 날아가는 건 괜찮지만 **내용이 끊기는 건 절대 안 된다.**
   (9) **잘게 썰지 마라.** 조각은 4개(이음새 3곳) 이하, skip 하나는 3초 이상을 줄이는 덩어리여야 한다. "예."·"응." 한마디만
       빼는 skip은 금지(자막에서 어차피 지운다 — 화면만 튄다). 한 문장 남기고 한 문장 빼는 식으로 걸러 뽑으면 주어("양은요")가
       사라지고 편집한 티가 난다. 곁길은 **덩어리째** 빼고, 남기는 조각은 그 자체로 말이 되는 4초 이상의 흐름이어야 한다.
  각 skip은 [첫 문장, 끝 문장] 번호 쌍이고 start·end·core는 뺄 수 없다. 들어내고 남는 길이가 {hard_max_sec:.0f}초
  이내면 원본 구간은 {max_span_sec:.0f}초까지 잡아도 된다. {hard_max_sec:.0f}초 이내 컷에도 늘어지는 구간이 있으면 빼서
  밀도를 올려라 — 단 위 5개 조건 중 하나라도 어기면 빼지 않는 쪽이 낫다.
- 길이(skip 제외 후): **40~60초가 기본이다.** 60초를 넘겨도 되는 건 중간을 빼면 무너지는 **실화·간증 한 편**뿐이고 그것도
  {hard_max_sec:.0f}초까지다. 가르침·처방·해설이 주된 컷은 60초를 넘기지 마라 — 넘으면 가장 약한 해설·반복부터 skip으로 빼거나,
  처방이 시작되는 문장으로 start를 당겨라(실측: 60초 넘는 설교 쇼츠는 좋아요율이 3분의 2, 우리 126·129초 클립은 같은 날
  올린 60초 안팎 클립보다 조회가 낮았다). 설정 없이 명제 한 문장만 뗀 15~20초 조각은 미달(크레센도+강한 착지가 붙은 25초부터 허용).
- 한 컷 = 한 명제. 컷끼리 같은 예화·같은 문장을 반복하지 마라(겹치면 더 강한 쪽 하나만). 단, 이 규칙은 "다른 주제를
  섞지 마라"는 뜻이지 **이어지는 한 이야기를 두 토막으로 내라는 뜻이 아니다.** 설정 → 전환 → 착지가 연달아 이어지면
  그건 컷 하나다(길면 skip으로 줄여라). 반으로 쪼개면 앞토막은 착지가 없고 뒤토막은 설정이 없어 둘 다 죽는다(실측).
- **start는 core와 같은 화제여야 한다.** 설교자가 말꼬리로 화제를 이어 가도 화제가 바뀌었으면 그 앞은 다른 이야기다.
  실측 실패: "나는 거룩한 교회를 믿습니다 → 교회 믿지 마세요, 이상한 교회 많아요, 사돈 교회도 알아보세요(교회 고르기)
  → 교회가 거룩해야 되잖아요, 세상보다 나아야(core)" — 앞 대목이 훅처럼 세 보여도 core와 다른 화제라 영상 앞이
  "뭔 얘기지?"가 됐다. 이럴 땐 core 화제가 **처음 나오는 문장**("교회가 거룩해야 되잖아요")을 start로 잡아라.
  같은 이유로 앞의 다른 화제를 skip으로 남기고 일부만 살리는 것도 금지.
- appeal: 재미 / 감동 / 뜨끔 / 교훈 / 위로 중 하나. 후보 절반 이상이 같은 appeal이면 나머지 요소를 놓친 것이니 다시 찾아라.
- scene: 이 컷의 내용을 한 줄로(구체가 드러나게. 예: "밥 식권을 헌금함에 넣은 청년, 목사가 아직 책상에 보관 중").

## 절대 제외
- 정치·특정 국가/민족/정당/정권/이념/전쟁을 다루거나 미화하는 구간, "역사적·국가적 사건 = 하나님의 직접 개입/섭리"
  비약(예: 소련 대사가 배탈로 회의에 빠져 대한민국이 살았다 → 섭리). 개인의 영적 진리가 아니면 제외.
- **편향된 주장**: 성별·세대·지역 등 집단을 일반화하거나("여자들은 ~해야", "남자들은 원래"), 사회 변화를 기독교·성경
  공로로 돌리는 대목(예: "여성 인권이 신장된 건 성경 때문 → 여성들은 남자보다 배나 감사해야"). 듣는 사람 절반이
  불편하고 사실 논쟁으로 번진다(사용자 지시). 실화가 구체적이어도 착지가 이런 주장이면 제외.
- **남을 비판·경계·폭로하는 대목**: 이단·사이비·타종교·타교단·다른 목회자/기도원/특정 집단·직군을 두고 "저들은
  가짜다/조심하라/그 유래는 이렇다"고 말하는 구간 전부(예: 이단 교주의 창시 일화, "○○ 사람들 조심하세요",
  "그거 점쟁이지 뭐예요"). 이야기가 아무리 구체적이고 흥미로워도 시청자에게 남는 감정이 '남 욕·경계'라 공유되지
  않고 채널이 논쟁에 끌려 들어간다(실측 실패). 경고형 명제("~조심해야 됩니다", "~은 가짜다")가 착지인 컷도 제외.
- **성경 인물 이야기가 주된 내용인 컷**(베드로·요나·모세·다윗·요셉·바울 등 인물의 행적을 따라가는 대목, "○○가
  어디로 가서 무엇을 했다"): 성경을 모르는 시청자에겐 남의 옛날이야기라 공감이 안 생긴다(사용자 지시). 성경 구절·
  인물이 **한두 문장 근거로만** 스쳐 가고 클립이 그것 없이도 서면 괜찮지만, 인물 이야기를 들어내면 클립이 무너지면
  제외다. 대신 그 대목이 착지하는 **일반적인 삶의 교훈**만 따로 서는지 보고, 서면 그 부분만 컷으로 잡아라.
- 본문 해설·강의만 있고 요소가 없는 것.
{extra}
## 개수
{min_clips}~{max_clips}개. 위 다섯 요소를 다 훑고도 5~6개뿐이면 그게 정직한 결과다 — 해설로 개수를 채우지 마라.
강한 순으로 정렬하라(0번째가 가장 강력).

## 문장 전사본
{format_sentences(sentences)}

## 출력 형식
다른 설명 없이 아래 JSON 배열만 출력하라(```json 코드블록). 번호는 위 S번호의 **정수**만. skip은 없으면 빈 배열.
```json
[
  {{"core": 123, "start": 118, "end": 131, "skip": [[121, 122], [127, 127]], "appeal": "감동",
    "scene": "내용 한 줄",
    "thesis": "착지 명제를 한 줄로(전사본 표현 그대로)",
    "why": "왜 이 대목에서 사람이 멈추는지 한 문장"}}
]
```
"""


# ---------------------------------------------------------------------------
# 3. 결정론적 검증·보정
# ---------------------------------------------------------------------------
_STRUCT_START = re.compile(
    r"^(자[,.]?\s*(그러면|그럼|그래서)?|그러면|그럼|다음으로|다음은|첫째|둘째|셋째|넷째|첫\s*번째|두\s*번째|세\s*번째|"
    r"네\s*번째|마지막으로|끝으로)[,\s]"
)
_CONNECTOR_END_WORDS = {
    "그런데", "근데", "그래서", "그러니까", "그니까", "그리고", "그러나", "왜냐하면", "왜냐면", "그러면", "그럼",
    "자", "또", "즉", "다시", "특히", "이제", "그", "저", "이", "어", "음", "에",
}
_CONNECTOR_START = re.compile(
    r"^(그래서|그러니까|그니까|그런데|근데|그리고|그러나|그러면|그럼|그래도|그렇기\s*때문에|왜냐하면|이것도|이런|그런|저런|"
    r"이게|그게|이거|그거|이건|그건|여기서|거기서|또|즉|다시\s*말하면)(이|그|저)?(\s|,|$)")
_INCOMPLETE_SUFFIX = re.compile(r"(는데|인데|한데|았는데|었는데|지만|라서|어서|아서|니까|으니까|려고|으려고|면서|으면서|고|며|든지|거든요|는데요|면|으면|하면|다가)$")
_STRONG_LANDING = re.compile(r"(축복합니다|축복하십니다|축원합니다|줄로\s*믿습니다|줄\s*믿습니다|믿습니다|바랍니다|바라겠습니다|소망합니다|원합니다|되시기를|되기를|아멘)")
_LANDING_FOLLOW_SEC = 8.0
# 2026-09-22 시도했다가 **되돌린** 규칙: 끝이 강한 착지가 아니면 뒤 14문장/75초 안의 마지막 착지까지 늘리기.
# 정답지로 재 보니 평균 소재 커버가 67%→61%로 떨어지고, 늘어난 길이 때문에 (5)가 시작을 핵심 문장 너머로
# 밀어 클립 하나가 통째로 탈락했다(HQMyIBO42-s 26%→0%). 모델이 중간 명제에서 끊는 문제는 실재하지만
# 결정론적 확장으로는 못 고친다 — 프롬프트 쪽에서 풀 것. 같은 아이디어를 다시 넣지 말 것.
# 2026-09-22 정답지 A/B로 30→45, 45→60 상향: 적중 6/7·커버 69%는 그대로인데 40초 미만 후보가 4개→2개로 줄었다.
# 벤치마크 상위 쇼츠 실측 길이가 59~111초라 30초대 후보는 '설정 없이 명제만' 쪽에 가깝다.
_SHORT_TARGET_SEC = 45.0       # 이보다 짧은 컷은 앞 설정을 보강
_SHORT_EXTEND_CAP_SEC = 60.0   # 보강해도 이 길이는 넘기지 않음
# 추임새만 있는 문장("예.", "응.", "어.", "아멘.", "할렐루야.") — 컷의 첫 문장으로는 죽은 1~2초.
_FILLER_ONLY = re.compile(r"^(>>\s*)?(예|네|응|어|음|에|아|자|그|아멘|할렐루야|그렇죠|그죠)[.!?,]*$")
# "에 에 환상과…", "어 그런데…". 단 '예/네'는 관형사·일상어로도 쓰여("네 이웃을 사랑하라")
# 맨 앞 한 번만으로는 추임새로 보지 않는다 — 문장부호가 붙거나 추임새가 이어질 때만 인정.
_FILLER_PREFIX = re.compile(
    r"^(>>\s*)?("
    r"(예|네|응|어|음|에|아)[.,!]\s*"
    r"|(응|어|음|에|아)\s+"
    r"|(예|네)\s+(?=(예|네|응|어|음|에|아)[\s.,!])"
    r")+"
)
_CONNECTOR_LOOKBACK = 3        # 접속어 시작을 고칠 때 뒤로 살펴볼 문장 수
_CONNECTOR_LOOKBACK_SEC = 20.0 # 뒤로 넓혀도 이만큼까지만
_TRANSITION_MAX_WORDS = 8      # 이보다 긴 접속어 문장은 '전환 추임새'가 아니라 내용 문장 → 앞으로 옮겨 버리지 않는다
_MERGE_GAP_SEC = 20.0          # 이 간격 이내로 붙은 두 컷은(사이에 대지 전환·착지가 없으면) 한 흐름으로 본다


# 훅으로 죽는 문장(2026-09-21 실측 zvsOYhjdmks): "2006년도 12월에 이곳에 성전 부지를 매입하고…"(연도 시작),
# "복음을 들고 태평양을 건너 대서양을 건너 시베리아 횡단 철도를 타고…"(29초짜리 한 문장). 접속어 교정(7)이
# "그리고 한 2년 동안…"을 고치려다 한 문장 앞의 연도 문장으로 옮겼다 — '접속어만 아니면 깨끗하다'고 봤기 때문.
_WEAK_HOOK_YEAR = re.compile(r"^\D{0,4}\d{4}\s*년")
_WEAK_HOOK_MAX_WORDS = 30
_WEAK_HOOK_MIN_DIGIT_GROUPS = 3
_WEAK_HOOK_LOOKAHEAD = 3  # 약한 훅을 고칠 때 앞(미래)으로 살펴볼 문장 수


def _is_weak_hook(text: str) -> bool:
    """첫 3초에 들리면 스크롤을 못 멈추는 문장: 연도로 시작, 숫자 나열, 너무 긴 문장."""
    t = text.strip()
    if not t:
        return True
    if len(t.split()) > _WEAK_HOOK_MAX_WORDS:
        return True  # 29초짜리 한 문장은 끝이 물음표여도 첫 3초가 죽는다(실측 "복음을 들고 태평양을 건너…")
    if t.endswith("?"):
        return False  # 짧은 질문은 훅이 된다
    if _WEAK_HOOK_YEAR.match(t):
        return True
    # 성경 장·절·편("시편 18편 19절")과 "18년 전"은 나열이 아니라 이야기의 설정이다 — 숫자 나열로 세지 않는다
    # (2026-11-06 실측: "그때 하나님께서 제게 주신 시편 18편 19절 말씀에 넓은 곳으로 인도하셨다"가 약한 훅으로 밀려
    # "그래서 그 말씀을 붙들고…"에서 시작 → 무슨 말씀인지 모르는 훅).
    digits = re.findall(r"\d+(?!\s*(?:편|장|절|년\s*전|년\s*만|년\s*동안|살|명|번째))", t)
    if len(digits) >= _WEAK_HOOK_MIN_DIGIT_GROUPS:
        return True
    return False


def _is_dirty_start(text: str) -> bool:
    """첫 문장으로 두면 '중간을 툭 자른' 훅이 되는 문장(접속어·지시어·구조 표지로 시작).

    말버릇 추임새("아 하나님께서 원하시면 나도 원하죠.")는 여기서 버리지 않는다 — 렌더 직전
    `trim_lead_words`가 그 단어(0.2~0.5초)만 잘라내고 나머지를 훅으로 쓴다. 예전엔 추임새 접두도
    '더러움'으로 보고 문장을 통째로 건너뛰어, 크레센도의 설정 문장이 날아갔다(2026-09-22 실측
    mjg0tcadzjY: "아 하나님께서 원하시면 나도 원하죠." → 이어지는 "여러분, 그렇지 않습니다."부터
    시작돼 반박의 대상이 사라짐). 문장 전체가 추임새인 것("예.", "아멘.")은 여전히 버린다."""
    t = text.strip()
    if not t or _FILLER_ONLY.match(t):
        return True
    return bool(_CONNECTOR_START.match(t) or _starts_with_structure_marker(t))


def _is_clean_start(text: str) -> bool:
    """시작을 옮길 때 '후보'로 삼아도 되는 문장인가 — 더럽지 않고, 착지도 아니고, 조각도 아니고, 약한 훅도 아님.
    (현재 시작이 고칠 대상인지는 _is_dirty_start/_is_weak_hook로 본다: "놀라운 신분이에요." 같은 짧은 선언은
    시작으로 이미 괜찮으므로 건드리지 않는다.)"""
    t = text.strip()
    if _is_dirty_start(t) or _is_weak_hook(t):
        return False
    if _STRONG_LANDING.search(t) or re.fullmatch(r"(>>\s*)?아멘[.!]?", t):
        return False
    # "피신하십시오." "권유를 합니다." 같은 1~2단어 조각은 시작으로 세울 수 없다(질문은 짧아도 훅이 된다).
    if len(t.split()) < 3 and not t.endswith("?"):
        return False
    return True


# 답을 품고 있는 수사 의문문("은혜로 사는 거 아니에요?", "마음이 지켜지던가요?", "계획해서 온 자가 어디 있습니까?").
# _is_incomplete는 '질문으로 끝나면 답이 다음 문장에 있다'고 보고 끝을 뒤로 늘리는데, 이 모양은 답이 다음 문장에
# 없다 — 그 자체가 펀치다. 2026-12-29 실측(nOUez83I-qY 둘째 편, 두 모델 모두): 모델이 펀치로 찍은
# "은혜로 사는 거 아니에요?" 뒤에 "그러나 여전히 사람들은 육신의 생각과 자기 뜻을 따라서 산답니다."가 붙어
# 반문으로 몰아간 끝이 김빠진 부연으로 바뀌었다(CY3XYY7Dj-U 셋째 편 "…지켜지던가요?"도 같은 모양).
_RHETORICAL_Q = re.compile(
    r"(아니(에요|예요|야|죠|지요|겠습니까|겠어요)|아닙니까|않(습니까|아요|나요|겠습니까|겠어요)|잖아요|던가요|"
    r"어디\s*있(습니까|어요|겠습니까|겠어요))\s*\?$"
)


def _is_rhetorical_question(text: str) -> bool:
    return bool(_RHETORICAL_Q.search(text.strip()))


def _is_incomplete(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    if t.endswith(","):
        return True
    if t.endswith("?"):
        return True  # 질문으로 끝나면 답이 다음 문장에 있다
    last = re.sub(r"[.!?。]+$", "", t.split()[-1])
    if last in _CONNECTOR_END_WORDS:
        return True
    if not _TERMINAL_PUNCT.search(t) and _INCOMPLETE_SUFFIX.search(last):
        return True
    return False


def _starts_with_structure_marker(text: str) -> bool:
    return bool(_STRUCT_START.match(text.strip()))


# ---- 점프컷(skip) ----------------------------------------------------------
# 2026-09-21 사용자: "너무 긴 부분은 과감하게 자르고 붙여도 된다, 자연스럽기만 하다면." 그전까지 컷은 연속 구간
# 하나뿐이라 3분짜리 이야기(교회 땅 이야기)는 앞을 잘라 반전의 전제를 잃거나 통째로 탈락했다. 이제 모델이
# "빼도 흐름이 안 깨지는 문장" 구간(skip)을 지정하고, 여기서 자연스러움을 검증한 뒤 렌더의 keep_ranges로 넘긴다.
def _parse_skips(raw_skip, n: int) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for r in raw_skip or []:
        try:
            a, b = int(r[0]), int(r[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if a > b:
            a, b = b, a
        a = max(0, a); b = min(n - 1, b)
        if a <= b:
            out.append((a, b))
    return _merge_ranges(out)


def _merge_ranges(rs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    rs = sorted(rs)
    out: list[tuple[int, int]] = []
    for a, b in rs:
        if out and a <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _clip_skips(skips: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    """start·end 문장은 뺄 수 없다 → skip을 (start, end) 안쪽으로 자른다."""
    out = []
    for a, b in skips:
        a2, b2 = max(a, start + 1), min(b, end - 1)
        if a2 <= b2:
            out.append((a2, b2))
    return out


# 이음새 판정 규칙은 **실제로 터진 쇼츠의 이음새 39곳**(정답지 26개 중 점프컷 18개)을 대조해 정한 것이다
# (2026-09-22). 사용자 요구: "누가 봐도 짜깁기해서 어색하게 잘리면 안 되고, 의미·맥락상 자연스럽게 이어져야 한다."
#   · 앞 문장 완결: 실제 이음새 39곳 전부가 지킴(위반 0) → 엄격히 유지.
#   · 지시어가 가리키는 대상이 남은 내용 안에 있을 것: 37/39가 지킴 → 이게 '어색한 짜깁기'의 진짜 신호다.
#   · 뒤 문장이 접속어면 무조건 금지: **틀린 규칙이었다.** 실제 이음새 8곳(21%)이 "그런데/근데/그래서/자,"로
#     시작하는데 전부 자연스럽다 — 접속어가 가리키는 건 잘려나간 부분이 아니라 '남아 있는 앞 문장'이기 때문.
#     그래서 접속어 금지는 없애고, 대상이 사라지는 경우만 막는다.
#   · 순서 표지(둘째/셋째)는 앞 항목이 잘리면 말이 안 되므로 계속 금지("자,"·"그러면"은 담화 표지라 허용).
_ORDINAL_START = re.compile(r"^(둘째|셋째|넷째|다섯째|두\s*번째|세\s*번째|네\s*번째|다음으로|마지막으로)[,\s]")
# "그 놀라운 능력이" — 지시어 + 명사. "그거/이게" 같은 대명사는 명사가 없어 대상 대조를 못 하므로 제외한다.
_DEMONSTRATIVE_REF = re.compile(r"^(?:>>\s*)?(이|그|저)\s+(\S{2,})")
_PARTICLE_TAIL = re.compile(r"(은|는|이|가|을|를|에|에서|의|도|만|과|와|로|으로|께서|한테|에게|이나|나)$")
# "그 아십니까" 처럼 지시어가 대상을 가리키지 않는 관용 표현(실제 이음새에서 오탐이던 것).
_DEMONSTRATIVE_IDIOM = re.compile(r"^(?:>>\s*)?(이|그|저)\s+(아십니까|아세요|뭐냐|뭡니까|누구|왜|어떻게)")


def _seam_problem(before: Sentence, after: Sentence, kept_before: str) -> str:
    """이음새(앞 문장 → 잘라낸 뒤 이어지는 문장)가 어색하면 이유를, 자연스러우면 빈 문자열을 돌려준다."""
    bt, at = before.text.strip(), after.text.strip()
    if _is_incomplete(bt) and not bt.endswith("?"):
        return f"앞 문장이 안 끝남('…{bt[-12:]}')"
    if _FILLER_ONLY.match(at):
        return f"뒤 문장이 추임새뿐('{at[:10]}')"
    if _ORDINAL_START.match(at):
        return f"뒤 문장이 순서 표지('{at[:10]}') — 앞 항목이 잘리면 말이 안 된다"
    m = _DEMONSTRATIVE_REF.match(at)
    if m and not _DEMONSTRATIVE_IDIOM.match(at):
        noun = _PARTICLE_TAIL.sub("", m.group(2))
        if len(noun) >= 2 and noun not in kept_before:
            return f"뒤 문장이 잘려나간 대상을 가리킴('{m.group(0)}')"
    return ""


def _sanitize_skips(
    skips: list[tuple[int, int]], sentences: list[Sentence], start: int, end: int, core: int, log: list[str],
) -> list[tuple[int, int]]:
    """자연스럽지 않은 skip은 버린다(위 규칙). 앞쪽 skip부터 차례로 확정하며, '남은 내용'은 그때까지
    확정된 skip을 뺀 텍스트로 계산한다 — 그래야 지시어의 대상이 실제로 남아 있는지 정확히 본다."""
    out: list[tuple[int, int]] = []
    gaps = performance_gaps(sentences)
    for a, b in _clip_skips(skips, start, end):
        if a <= core <= b:
            log.append(f"skip S{a}~S{b} 핵심 문장 포함 → 무시"); continue
        # 공연·행동 순간(말 없는 공백 + 뒤따르는 박수·웃음)은 그 공백 양쪽 문장을 들어내면 사라진다 → 그런 skip은 버린다.
        hit = [g for g in gaps if a <= g <= b + 1 and start < g <= end]
        if hit:
            log.append(f"skip S{a}~S{b} 공연·반응 순간(S{hit[0]} 앞 공백) 포함 → 무시"); continue
        kept_before = " ".join(
            s.text for i0, i1 in kept_runs(start, a - 1, out) for s in sentences[i0: i1 + 1]
        )
        why = _seam_problem(sentences[a - 1], sentences[b + 1], kept_before)
        if why:
            log.append(f"skip S{a}~S{b} {why} → 무시"); continue
        out.append((a, b))
    return _merge_ranges(out)


def kept_runs(start: int, end: int, skips: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """start~end에서 skip을 뺀 '남는 문장 구간'(inclusive) 목록."""
    runs: list[tuple[int, int]] = []
    cur = start
    for a, b in _clip_skips(skips, start, end):
        if a > cur:
            runs.append((cur, a - 1))
        cur = b + 1
    if cur <= end:
        runs.append((cur, end))
    return runs


# 공연·행동 순간(말 없는 공백)은 통째로 남기면 23초짜리 피아노가 되고 통째로 빼면 하이라이트가 사라진다 →
# 앞 8초(연주가 시작되는 걸 보여줌) + 반응 직전 2초만 남긴다. 길이 계산(_eff_dur)과 절대초 구간(cut_keep_ranges)이
# 같은 규칙을 써야 검증 길이와 렌더 길이가 맞는다.
_PERF_KEEP_HEAD_SEC = 8.0
_PERF_KEEP_TAIL_SEC = 2.0
_perf_gap_cache: dict[tuple[int, int], set[int]] = {}


def _perf_gaps_cached(sentences: list[Sentence]) -> set[int]:
    key = (id(sentences), len(sentences))
    g = _perf_gap_cache.get(key)
    if g is None:
        g = performance_gaps(sentences)
        if len(_perf_gap_cache) > 8:
            _perf_gap_cache.clear()
        _perf_gap_cache[key] = g
    return g


def _run_abs_ranges(sentences: list[Sentence], a: int, b: int, e_override: float | None = None) -> list[list[float]]:
    """남는 문장 구간 a~b를 절대초 범위 목록으로. 안에 긴 공연 공백이 있으면 앞 8초+끝 2초만 남기고 가운데를 비운다."""
    s0, e0 = float(sentences[a].start), float(sentences[b].end if e_override is None else e_override)
    out: list[list[float]] = []
    cur = s0
    for g in sorted(_perf_gaps_cached(sentences)):
        if not (a < g <= b):
            continue
        g_start, g_end = float(sentences[g - 1].end), float(sentences[g].start)
        if g_end - g_start <= _PERF_KEEP_HEAD_SEC + _PERF_KEEP_TAIL_SEC + 2.0:
            continue
        out.append([cur, g_start + _PERF_KEEP_HEAD_SEC])
        cur = g_end - _PERF_KEEP_TAIL_SEC
    out.append([cur, e0])
    return [r for r in out if r[1] - r[0] > 0.1]


def _eff_dur(sentences: list[Sentence], start: int, end: int, skips: list[tuple[int, int]]) -> float:
    """skip을 들어낸 뒤 실제 남는 길이(초). 공연 공백은 앞 8초+끝 2초만 센다(_run_abs_ranges와 동일)."""
    return sum(r[1] - r[0] for a, b in kept_runs(start, end, skips) for r in _run_abs_ranges(sentences, a, b))


# 들어내면 안 되는 skip 되살리기(2026-09-27 실신고 "재밌는 부분·핵심을 잘랐다", 1GM 실측).
#   · 땅끝 마을: 안 잘라도 59초인데 '밀도'용으로 "하나님은 버리지 아니하시고 회개하는 자를 탁 받아 주시고…"(착지의
#     근거)를 뺐다. → 안 빼도 max_duration_sec 안에 들면 추임새 말고는 빼지 않는다.
#   · 호텔밥: 모델 스스로 why에 "직접 요리해 먹는다"를 이유로 적어 놓고 그 문장(S214)을 뺐다. → scene·why·thesis에 쓴
#     구체어가 들어 있는 문장은 되살린다(상한 안에서).
_GENERIC_TOKENS = {
    "하나님", "하나님이", "예수님", "주님", "우리", "우리가", "여러분", "사람", "사람들", "그리고", "그래서", "그런데",
    "이것", "그것", "때문", "정말", "모든", "하는", "있는", "없는", "것이", "것을", "거예요", "합니다", "입니다",
}


def _content_stems(text: str) -> set[str]:
    out: set[str] = set()
    for tok in re.findall(r"[가-힣A-Za-z0-9%]+", text or ""):
        stem = _PARTICLE_TAIL.sub("", tok) if len(tok) > 2 else tok
        stem = re.sub(r"(해|하|했|합|하는|해요|합니다|한다|하고|해서|먹는다|먹고)$", "", stem) or stem
        if len(stem) >= 2 and tok not in _GENERIC_TOKENS and stem not in _GENERIC_TOKENS:
            out.add(stem)
    return out


# 결론 접속어 — 이 말로 시작하는 문장은 바로 앞 내용을 근거로 삼는다. 그 근거를 점프컷으로 들어내면
# 결론이 허공에서 튀어나온다(2026-10-27 실신고 Nq9ZP8NiHQ0 둘째 편: "그래서 하나님의 감동은 지금도 **기도하는**
# 사람에게 임한다"의 '기도'가 처음 나오는 "그래서 우리가 성경 읽을 때 기도하는 거예요"(S225~227) 26초를 들어냄 →
# "너무 띄어버려서 의미 이해가 안 간다"). 2026-09-22에 접속어 시작 자체는 금지하지 않기로 했으므로 시작은 허용하되,
# 결론 문장의 **새 내용어가 잘린 구간에서 처음 나오면** 그 문장부터 되살린다(지시대상 보존 규칙의 내용어 확장).
_CONCLUSION_START = re.compile(
    r"^(?:>>\s*)?(그래서|그러므로|그러니까|그니까|따라서|그렇기\s*때문에|결국|마찬가지로|그래야|그러면|그럼)(\s|,)")
_BRIDGE_LOOKBACK = 5            # 결론 문장 앞 잘린 구간에서 근거 문장을 찾는 최대 문장 수
_BRIDGE_MAX_SEC = 18.0          # 되살리는 근거 구간의 최대 길이
_ENDING_STEM = re.compile(r"(입니다|습니다|합니다|됩니다|거예요|거죠|니다|세요|어요|아요|것이|것을|것도|거야|겁니다)$")


def _restore_bridges(
    keep: set[int], sentences: list[Sentence], hard_cap_sec: float, log: list[str],
) -> tuple[set[int], set[int]]:
    """점프컷 뒤 첫 문장이 결론 접속어로 시작하고, 그 문장의 내용어가 남은 앞 내용엔 없고 잘린 구간에 있으면
    그 근거 문장부터 결론 직전까지 되살린다(길이 상한 hard_cap_sec 안에서). (새 keep, 되살린 문장들)."""
    keep = set(keep)
    restored: set[int] = set()

    def _total(ids: set[int]) -> float:
        s = sorted(ids)
        tot, a = 0.0, None
        for k, i in enumerate(s):
            a = i if a is None else a
            if k + 1 == len(s) or s[k + 1] != i + 1:
                tot += sentences[i].end - sentences[a].start; a = None
        return tot

    runs = _runs_of(keep)
    for k in range(1, len(runs)):
        a = runs[k][0]
        pb = runs[k - 1][1]
        if a - pb <= 1:
            continue
        head = sentences[a].text.strip()
        if not _CONCLUSION_START.match(head):
            continue
        kept_before = " ".join(sentences[i].text for i in sorted(keep) if i < a)
        # 서술 어미 덩어리("것입니다", "거예요")는 내용어가 아니다 — 이걸로 매칭하면 아무 문장이나 근거가 된다(실측 S227).
        missing = {t for t in _content_stems(head) if t not in kept_before and not _ENDING_STEM.search(t)}
        if not missing:
            continue
        found = None
        for j in range(a - 1, max(pb, a - 1 - _BRIDGE_LOOKBACK), -1):
            if _FILLER_ONLY.match(sentences[j].text.strip()):
                continue
            hit = sorted(t for t in missing if t in sentences[j].text)
            if hit:
                found = (j, hit)
                break
        if found is None:
            continue
        j, hit = found
        span = set(range(j, a))
        add_sec = sentences[a - 1].end - sentences[j].start
        if add_sec > _BRIDGE_MAX_SEC or _total(keep | span) > hard_cap_sec:
            log.append(f"S{a} 결론('{head[:12]}…')의 근거 S{j}({hit[:2]}) 되살리면 {add_sec:.0f}초/총 {_total(keep | span):.0f}초 — 포기")
            continue
        keep |= span
        restored |= span
        log.append(f"S{a} 결론('{head[:12]}…')의 근거어 {hit[:2]}가 잘린 S{j}에 있음 → S{j}~S{a - 1} 되살림(+{add_sec:.0f}초)")
    return keep, restored


def _restore_bridges_in_skips(
    skips: list[tuple[int, int]], sentences: list[Sentence], start: int, end: int, hard_cap_sec: float, log: list[str],
) -> list[tuple[int, int]]:
    """(start,end,skip) 표현용 래퍼 — 일반 컷 검증(verify_and_fix)에서 쓴다."""
    if not skips:
        return skips
    keep = {i for a, b in kept_runs(start, end, skips) for i in range(a, b + 1)}
    keep, _ = _restore_bridges(keep, sentences, hard_cap_sec, log)
    ids = sorted(keep)
    return _merge_ranges([(a + 1, b - 1) for a, b in zip(ids, ids[1:]) if b > a + 1])


def _restore_costly_skips(
    raw: dict, skips: list[tuple[int, int]], sentences: list[Sentence], start: int, end: int,
    max_sec: float, hard_max_sec: float, log: list[str],
) -> list[tuple[int, int]]:
    if not skips:
        return skips

    def _is_filler(i: int) -> bool:
        return bool(_FILLER_ONLY.match(sentences[i].text.strip())) or len(sentences[i].text.split()) <= 1

    def _filler_only_skips(sk: list[tuple[int, int]]) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        for a, b in sk:
            run: int | None = None
            for i in range(a, b + 1):
                if _is_filler(i):
                    run = i if run is None else run
                elif run is not None:
                    out.append((run, i - 1)); run = None
            if run is not None:
                out.append((run, b))
        return out

    # (a) 안 잘라도 목표 길이 안 → 추임새만 빼고 전부 되살린다
    if _eff_dur(sentences, start, end, []) <= max_sec + 1.0:
        kept = _filler_only_skips(skips)
        if kept != skips:
            log.append(f"skip 되살림: 안 잘라도 {_eff_dur(sentences, start, end, []):.0f}초(≤{max_sec:.0f}) — 추임새만 뺀다")
        return kept
    # (b) 모델이 scene·why·thesis에 쓴 구체어가 든 문장은 되살린다(상한 안에서만, 문장 단위)
    key = _content_stems(" ".join(str(raw.get(k) or "") for k in ("scene", "why", "thesis")))
    if not key:
        return skips
    cur = list(skips)
    for a, b in skips:
        for i in range(a, b + 1):
            kept_text = " ".join(
                sentences[x].text for r0, r1 in kept_runs(start, end, cur) for x in range(r0, r1 + 1)
            )
            hit = sorted(t for t in key if t in sentences[i].text and t not in kept_text)
            if not hit:
                continue
            trial: list[tuple[int, int]] = []
            for c0, c1 in cur:
                if c0 <= i <= c1:
                    if c0 <= i - 1:
                        trial.append((c0, i - 1))
                    if i + 1 <= c1:
                        trial.append((i + 1, c1))
                else:
                    trial.append((c0, c1))
            if _eff_dur(sentences, start, end, trial) <= hard_max_sec:
                log.append(f"S{i} 되살림: 장면/이유의 핵심어 {hit[:3]} 가 이 문장에만 있음")
                cur = trial
            else:
                log.append(f"S{i}에 핵심어 {hit[:3]} 있으나 되살리면 {hard_max_sec:.0f}초 초과 — 유지")
    return _merge_ranges(cur)


_SUBJECT_LOOKBACK = 2
_SUBJECT_LOOKBACK_SEC = 15.0
_SUBJECT_PREV_MAX_WORDS = 22


def _recover_subject_start(
    raw: dict, sentences: list[Sentence], start: int, end: int, hard_max_sec: float, max_span_sec: float,
    skips: list[tuple[int, int]],
) -> int | None:
    """훅 문장이 가리키는 대상(scene/why/thesis에 적힌 고유명사·지시어의 명사)이 바로 앞 문장에서 처음 나오면 그 문장 번호."""
    if start <= 0:
        return None
    head = sentences[start].text
    wanted: set[str] = set()
    m = _DEMONSTRATIVE_REF.match(head.strip())
    if m and not _DEMONSTRATIVE_IDIOM.match(head.strip()):
        noun = _PARTICLE_TAIL.sub("", m.group(2))
        if len(noun) >= 2:
            wanted.add(noun)
    meta = " ".join(str(raw.get(k) or "") for k in ("scene", "why", "thesis"))
    head_stems = _content_stems(head)
    body_stems = _content_stems(" ".join(s.text for s in sentences[start + 1: end + 1]))
    for stem in _content_stems(meta):
        # 설정에 적힌 구체어(인명·지명·사물) 중 훅 문장엔 없지만 컷 본문엔 나오는 것 — 이 컷이 '그것'에 대한 이야기라는 뜻
        if stem not in head_stems and stem in body_stems and len(stem) >= 2 and not stem.isdigit():
            wanted.add(stem)
    if not wanted:
        return None
    for k in range(1, _SUBJECT_LOOKBACK + 1):
        j = start - k
        if j < 0:
            break
        sj = sentences[j]
        if sentences[start].start - sj.start > _SUBJECT_LOOKBACK_SEC:
            break
        if (
            _starts_with_structure_marker(sj.text) or _STRONG_LANDING.search(sj.text)
            or _FILLER_ONLY.match(sj.text.strip()) or re.fullmatch(r"(>>\s*)?아멘[.!]?", sj.text.strip())
            or len(sj.text.split()) > _SUBJECT_PREV_MAX_WORDS or _is_weak_hook(sj.text)
        ):
            break
        stems_j = _content_stems(sj.text)
        # 지시어의 명사는 부분 일치("말씀" ⊂ "말씀에"), 설정 구체어는 어간 일치
        hit = [w for w in wanted if w in stems_j or any(w in s for s in stems_j)]
        if not hit:
            continue
        if _eff_dur(sentences, j, end, skips) > hard_max_sec or sentences[end].end - sj.start > max_span_sec:
            break
        return j
    return None


# 점프컷을 '편집한 티 안 나게' 다듬기(2026-11-15 사용자: "흐름이 어색하다, 중요한 건 자연스럽게 편집").
# 실측(1jRnbkxEOgI 재분석 9컷): 이 설교자는 문장의 6%가 "예."·"응." 한마디다(19편 중앙값). 모델이 그걸 하나씩 skip으로
# 빼서 0.3~1.5초짜리 점프컷이 컷마다 1~3개 생겼고(자막에선 어차피 추임새를 지운다 — 화면만 튄다), 조각 상한이 없어
# 56초 컷이 6조각(한 조각 3초)으로 쪼개져 "양은요"라는 주어까지 사라졌다. 나열 컷에만 있던 상한을 일반 컷에도 건다.
#   · 2.5초도 못 줄이는 skip은 되살린다 — 얻는 것 없이 화면만 튄다.
#   · 두 skip 사이에 낀 4초 미만 조각(번쩍 지나가는 한마디)은 옆 skip을 되살려 붙이고, 길이가 안 되면 그 조각도 뺀다.
#   · 조각은 4개(이음새 3곳)까지. 넘으면 가장 적게 줄이는 skip부터 되살린다(길이 상한 안에서).
_SEAM_MIN_GAIN_SEC = 2.5
_SEAM_MIN_RUN_SEC = 4.0
_SEAM_MAX_PIECES = 4


def _naturalize_skips(
    skips: list[tuple[int, int]], sentences: list[Sentence], start: int, end: int, core: int,
    hard_max_sec: float, log: list[str],
) -> list[tuple[int, int]]:
    skips = _merge_ranges(_clip_skips([tuple(s) for s in skips], start, end))
    if not skips:
        return skips

    def eff(sk: list[tuple[int, int]]) -> float:
        return _eff_dur(sentences, start, end, sk)

    def gain(sk: list[tuple[int, int]], s: tuple[int, int]) -> float:
        return eff([x for x in sk if x != s]) - eff(sk)

    for s in list(skips):
        g = gain(skips, s)
        rest = [x for x in skips if x != s]
        if g < _SEAM_MIN_GAIN_SEC and eff(rest) <= hard_max_sec:
            log.append(f"skip S{s[0]}~S{s[1]} 되살림: {g:.1f}초밖에 못 줄이는 점프컷(화면만 튄다)")
            skips = rest
    changed = True
    while changed and skips:
        changed = False
        runs = kept_runs(start, end, skips)
        for i in range(1, len(runs) - 1):
            a, b = runs[i]
            run_sec = sum(r[1] - r[0] for r in _run_abs_ranges(sentences, a, b))
            if run_sec >= _SEAM_MIN_RUN_SEC:
                continue
            left = next((x for x in skips if x[1] == a - 1), None)
            right = next((x for x in skips if x[0] == b + 1), None)
            if left is None or right is None:
                continue
            for s in sorted((left, right), key=lambda x: gain(skips, x)):
                rest = [x for x in skips if x != s]
                if eff(rest) <= hard_max_sec:
                    log.append(f"skip S{s[0]}~S{s[1]} 되살림: 사이에 낀 조각 S{a}~S{b}가 {run_sec:.1f}초뿐")
                    skips, changed = rest, True
                    break
            if changed:
                break
            if not (a <= core <= b):
                kept_before = " ".join(
                    x.text for i0, i1 in kept_runs(start, left[0] - 1, skips) for x in sentences[i0: i1 + 1]
                )
                if not _seam_problem(sentences[left[0] - 1], sentences[right[1] + 1], kept_before):
                    log.append(f"조각 S{a}~S{b}({run_sec:.1f}초) 제거: 두 점프컷 사이 한마디")
                    skips = _merge_ranges([x for x in skips if x not in (left, right)] + [(left[0], right[1])])
                    changed = True
                    break
    while len(kept_runs(start, end, skips)) > _SEAM_MAX_PIECES:
        s = min(skips, key=lambda x: gain(skips, x))
        rest = [x for x in skips if x != s]
        if eff(rest) > hard_max_sec:
            log.append(f"조각 {len(kept_runs(start, end, skips))}개 — 더 되살리면 {hard_max_sec:.0f}초 초과라 유지")
            break
        log.append(f"skip S{s[0]}~S{s[1]} 되살림: 조각 {_SEAM_MAX_PIECES}개 상한")
        skips = rest
    return skips


def verify_and_fix(
    raw: dict,
    sentences: list[Sentence],
    min_sec: float,
    max_sec: float,
    hard_max_sec: float,
    max_span_sec: float | None = None,
    trust_bounds: bool = False,
) -> tuple[dict | None, list[str]]:
    """모델의 컷(문장 번호)을 벤치마크 뼈대 기준으로 검증·보정한다.

    trust_bounds=True(정밀 패스의 답을 검증할 때): 시작·끝을 옮기는 휴리스틱(축복 착지 포함·짧은 컷 앞 보강·약한 훅
    당기기·접속어 시작 고치기)을 적용하지 않고 모델이 정한 경계를 그대로 둔다. 2026-11-15 실측(nOUez83I-qY): 정밀
    패스가 컷을 하나씩 읽고 고친 5건 — "누구 노트인지 세우는 문장부터 시작", "축복 공식 전에 끊기", "'결론을
    말씀드립니다' 빼기" — 을 이 휴리스틱들이 전부 원래대로 되돌렸다(로그엔 changed=True인데 결과는 그대로).
    1차 패스의 거친 경계를 다듬으려고 만든 규칙이, 문장을 읽고 내린 판단을 덮어쓰면 안 된다.

    길이 규칙은 전부 skip(점프컷)을 들어낸 뒤의 '실제 남는 길이'로 재고, 원본 구간(start~end)은 max_span_sec까지 허용.
    반환: (보정된 컷 dict 또는 None(탈락), 적용한 보정 로그). 보정된 컷의 skip은 검증을 통과한 것만 남는다."""
    n = len(sentences)
    log: list[str] = []
    if max_span_sec is None:
        max_span_sec = hard_max_sec * 2
    try:
        core = int(raw["core"]); start = int(raw["start"]); end = int(raw["end"])
    except (KeyError, TypeError, ValueError):
        return None, ["번호 파싱 실패"]
    if not (0 <= core < n):
        return None, [f"core S{core} 범위 밖"]
    start = max(0, min(start, n - 1)); end = max(0, min(end, n - 1))
    if end < start:
        start, end = end, start
    # (1) 핵심 문장 포함
    if core < start:
        log.append(f"start S{start}→S{core} (핵심 문장 포함)"); start = core
    if core > end:
        log.append(f"end S{end}→S{core} (핵심 문장 포함)"); end = core
    # (0) 점프컷: 자연스럽지 않은 skip은 여기서 미리 버려 길이 계산에 끼지 않게 한다
    skips = _sanitize_skips(_parse_skips(raw.get("skip"), n), sentences, start, end, core, log)
    if skips:
        log.append("skip " + ", ".join(f"S{a}~S{b}" for a, b in skips))
    model_start, model_end = start, end

    def span(a: int, b: int) -> float:
        return sentences[b].end - sentences[a].start

    def dur(a: int, b: int) -> float:
        return _eff_dur(sentences, a, b, skips)

    # (2) 첫 문장이 구조 표지("둘째,", "자, 그러면")·추임새("예.", "응.")면 떼어낸다
    while start < core and (
        _starts_with_structure_marker(sentences[start].text) or _FILLER_ONLY.match(sentences[start].text.strip())
    ):
        log.append(f"start S{start} 구조 표지/추임새 제거 → S{start+1}"); start += 1
    # 끝이 "예."/"응." 같은 추임새면 뗀다("아멘."은 착지라 유지)
    while end > core and _FILLER_ONLY.match(sentences[end].text.strip()) and not re.search(r"아멘", sentences[end].text):
        log.append(f"end S{end} 추임새 제거 → S{end-1}"); end -= 1
    # (3) 끝이 미완(접속형·질문·쉼표)이면 착지까지 확장(최대 4문장, 상한 내)
    #     단, 모델이 끝으로 고른 문장이 답을 품은 수사 의문문이면 그 자체가 착지다 — 늘리지 않는다.
    steps = 0
    while (_is_incomplete(sentences[end].text) and end + 1 < n and steps < 4
           and not (end == model_end and _is_rhetorical_question(sentences[end].text))):
        if dur(start, end + 1) > hard_max_sec or span(start, end + 1) > max_span_sec:
            break
        log.append(f"end S{end} 미완 → S{end+1}"); end += 1; steps += 1
    # (4) 바로 다음 문장이 축복·믿습니다·아멘 착지면 벤치마크처럼 그것까지 포함
    if end + 1 < n:
        nxt = sentences[end + 1]
        if (
            _STRONG_LANDING.search(nxt.text)
            and not _STRONG_LANDING.search(sentences[end].text)
            and not _starts_with_structure_marker(nxt.text)
            and nxt.start - sentences[end].end <= _LANDING_FOLLOW_SEC
            and dur(start, end + 1) <= hard_max_sec and span(start, end + 1) <= max_span_sec
        ):
            log.append(f"end S{end} → S{end+1} (축복 착지 포함)"); end += 1
    # "아멘." 한 단어 문장이 바로 뒤에 붙어 있으면 포함(청중 아멘 직후가 자연스러운 끝점)
    if (
        end + 1 < n and re.fullmatch(r"(>>\s*)?아멘[.!]?", sentences[end + 1].text.strip())
        and dur(start, end + 1) <= hard_max_sec and span(start, end + 1) <= max_span_sec
    ):
        end += 1
    # (5) 길이 상한: 앞에서 자른다(핵심 문장은 유지). 남는 길이(skip 제외)와 원본 구간 둘 다 본다.
    while (dur(start, end) > hard_max_sec or span(start, end) > max_span_sec) and start < core:
        start += 1
    if dur(start, end) > hard_max_sec:
        return None, log + [f"길이 {dur(start,end):.0f}초 > 상한 {hard_max_sec:.0f}초, 핵심 문장 유지 불가 → 탈락"]
    if span(start, end) > max_span_sec:
        return None, log + [f"원본 구간 {span(start,end):.0f}초 > 상한 {max_span_sec:.0f}초 → 탈락"]
    # (6) 짧은 컷은 앞쪽 설정을 보강한다. 벤치마크 최단이 42초인데 모델은 명제 문장 근처만 24~25초로
    #     뚝 떼는 경향이 있다(실측 1GM: "우리를 보실 때 이뻐 죽겠어" 24초). 바로 앞 문장이 축복 착지·
    #     구조 표지·"아멘"(=앞 생각의 끝)이 아니면 30초가 될 때까지(최대 45초) 앞으로 넓힌다.
    #     단, 새 첫 문장이 "그래서/그런데/이런…"처럼 앞을 전제하는 접속어·지시어로 시작하면 거기서
    #     멈추지 않고 더 앞의 깨끗한 문장을 찾되, 못 찾으면 모델이 준 시작을 그대로 둔다
    #     (실측: "하나님이 버리셨느냐?"가 "그래서 우리가 하나님의 마음을 가져야 돼"로 밀린 사고).
    probe = start
    committed = start
    steps = 0
    while dur(committed, end) < _SHORT_TARGET_SEC and probe > 0 and steps < 5:
        prev = sentences[probe - 1]
        if (
            _starts_with_structure_marker(prev.text)
            or _STRONG_LANDING.search(prev.text)
            or re.fullmatch(r"아멘[.!]?", prev.text.strip())
            or dur(probe - 1, end) > _SHORT_EXTEND_CAP_SEC
        ):
            break
        probe -= 1; steps += 1
        if not _CONNECTOR_START.match(prev.text.strip()) and not _is_weak_hook(prev.text):
            committed = probe
    if committed != start:
        log.append(f"start S{start} → S{committed} (짧은 컷 앞 설정 보강)"); start = committed
    # (7) 첫 문장이 접속어·지시어("그래서/그니까/그러나/이런…")로 시작하면 앞 문맥을 전제하는
    #     '중간을 툭 자른' 훅이다(2026-09-18 실측 1GM: 6개 중 3개가 이렇게 시작, hook 3~4점).
    #     모델에게 하지 말라고 써 놔도 실행마다 다르게 나오므로 여기서 결정론적으로 고친다:
    #     먼저 뒤로 최대 3문장(20초) 안에서 깨끗한 문장을 찾되 축복 착지·아멘·구조 표지(=앞 생각의
    #     끝/새 대지)를 넘어가진 않는다. 못 찾으면 앞으로(핵심 문장까지) 첫 깨끗한 문장으로 옮긴다.
    if _is_dirty_start(sentences[start].text):
        moved = None
        nearest_clean = None
        for k in range(1, _CONNECTOR_LOOKBACK + 1):
            j = start - k
            if j < 0:
                break
            sj = sentences[j]
            if (
                _starts_with_structure_marker(sj.text)
                or _STRONG_LANDING.search(sj.text)
                or re.fullmatch(r"(>>\s*)?아멘[.!]?", sj.text.strip())
                or sentences[start].start - sj.start > _CONNECTOR_LOOKBACK_SEC
                or dur(j, end) > hard_max_sec or span(j, end) > max_span_sec
            ):
                break
            if _is_clean_start(sj.text):
                if nearest_clean is None:
                    nearest_clean = j
                # 질문 문장("베드로가 어디 가서 순교합니까?")은 벤치마크형 훅이라 창 안에 있으면 그쪽을 택한다
                if sj.text.strip().endswith("?"):
                    moved = j
                    break
        if moved is None:
            moved = nearest_clean
        # 앞으로 옮기는 건 첫 문장이 짧은 전환("그래서 우리가 하나님의 마음을 가져야 돼.")일 때만.
        # "그래서 베드로가 … 쿠오바디스 영화의 한 장면에 보면 …"처럼 긴 내용 문장은 '그래서'가
        # 말버릇일 뿐 설정이 들어 있어 잘라내면 이야기가 무너진다(실측 1GM 쿠오바디스).
        if moved is None and len(sentences[start].text.split()) <= _TRANSITION_MAX_WORDS:
            for j in range(start + 1, core + 1):
                if _is_clean_start(sentences[j].text) and dur(j, end) >= min_sec * 0.8:
                    moved = j
                    break
        if moved is not None:
            log.append(f"start S{start} 접속어 시작 → S{moved} (깨끗한 첫 문장)"); start = moved
    # (8) 첫 문장이 약한 훅(연도 시작·숫자 나열·30단어 넘는 긴 문장)이면 앞(미래)으로 최대 3문장 안에서
    #     더 나은 훅을 찾는다: 질문 > 6단어 이상의 깨끗한 문장 > 첫 깨끗한 문장. 설정이 조금 빠져도 훅이 사는
    #     쪽이 낫다(실측 zvs: "복음을 들고 태평양을 건너…" 29초 문장 → "와서 1년도 안 돼서 돌아가신 선교사님들…").
    if _is_weak_hook(sentences[start].text) and start < core:
        best = None
        for j in range(start + 1, min(core, start + _WEAK_HOOK_LOOKAHEAD) + 1):
            tj = sentences[j].text.strip()
            if not _is_clean_start(tj) or dur(j, end) < min_sec * 0.8:
                continue
            if tj.endswith("?"):
                best = j; break
            if best is None or (len(sentences[best].text.split()) < 6 <= len(tj.split())):
                best = j
        if best is not None:
            log.append(f"start S{start} 약한 훅(연도/나열/장문) → S{best}"); start = best
    # (9) 훅이 가리키는 대상이 바로 앞 문장에 있으면 그 문장부터 시작한다(2026-11-06 실측 두 건).
    #     · "청력을 잃은 음악가가 귀가 안 들린다는 건 얼마나 절망적입니까?"(질문이라 훅으로 뽑힘) — 누구 얘기인지는
    #       바로 앞 "천재 음악가 베토벤은 인생 후반부에 청력을 잃었어요"에 있다. 모델이 scene에 '베토벤'을 적어 놓고도
    #       '인물 소개 시작 금지' 규칙 때문에 그 문장을 뺐다.
    #     · "그래서 그 말씀을 붙들고…" — '그 말씀'이 무엇인지는 앞 문장("…시편 18편 19절 말씀에 넓은 곳으로…")에 있다.
    #     이음새의 '지시대상 보존' 규칙을 컷의 시작에도 적용한다: 앞 1~2문장(15초) 안에 그 대상이 처음 나오고, 그 문장이
    #     착지·구조 표지·추임새가 아니면 거기서 시작한다. 길이 상한 안에서만.
    moved_to = _recover_subject_start(raw, sentences, start, end, hard_max_sec, max_span_sec, skips)
    if moved_to is not None and moved_to != start:
        log.append(f"start S{start} → S{moved_to} (훅의 대상이 앞 문장에 있음)"); start = moved_to
    if trust_bounds and (start, end) != (model_start, model_end):
        log.append(f"정밀 패스 경계 유지 S{model_start}~S{model_end} (규칙 보정 S{start}~S{end}는 적용 안 함)")
        start, end = model_start, model_end
    skips = _sanitize_skips(skips, sentences, start, end, core, log)
    skips = _restore_costly_skips(raw, skips, sentences, start, end, max_sec, hard_max_sec, log)
    skips = _restore_bridges_in_skips(skips, sentences, start, end, hard_max_sec, log)
    skips = _naturalize_skips(skips, sentences, start, end, core, hard_max_sec, log)
    # 하한은 config min_duration_sec 그대로 적용한다(예전 0.8배 여유는 30초대 반쪽 후보를 통과시켰다 —
    # 2026-09-22 정답지 A/B: 하한을 엄격히 해도 적중 6/7·커버 70% 유지, 40초 미만 후보만 2개→1개로 줄었다).
    if dur(start, end) < min_sec:
        return None, log + [f"길이 {dur(start,end):.0f}초 < 하한 {min_sec:.0f}초 → 탈락"]
    # 시작을 당긴 뒤 skip 재검사로 들어낼 구간이 되살아나면 상한을 넘을 수 있다. 예전엔 여기서 안 막아
    # main.py가 '스냅 후 과확장'이라는 엉뚱한 로그로 조용히 버렸다 → 원인이 보이게 여기서 판정한다.
    if dur(start, end) > hard_max_sec:
        return None, log + [f"skip 재검사 후 길이 {dur(start,end):.0f}초 > 상한 {hard_max_sec:.0f}초 → 탈락"]
    fixed = dict(raw); fixed.update({"core": core, "start": start, "end": end, "skip": [list(s) for s in skips]})
    return fixed, log


_REFINE_BEFORE = 6   # 컷 앞으로 보여줄 문장 수
_REFINE_AFTER = 4    # 컷 뒤로 보여줄 문장 수
_REPAIR_BEFORE = 16  # 이해도 수선 때 컷 앞으로 보여줄 문장 수


def build_refine_prompt(cuts: list[dict], sentences: list[Sentence], hard_max_sec: float) -> str:
    """2차 정밀 패스 프롬프트: 컷 하나씩, 그 주변 전사본만 보고 경계·이음새를 다시 본다.

    왜(2026-11-06 사용자): "같은 Opus인데 하나씩 짚어 주면 잘하고 한 번에 뽑으면 왜 못하냐." 1차 패스는 300문장 + 규칙
    3천 단어를 한 번에 읽고 8개를 한꺼번에 내놓는다 — 사람이 하나씩 할 때처럼 '이 컷만' 앞뒤를 읽고 확인하는 단계가
    없었다. 이 패스는 그 확인 단계다: 컷마다 ±몇 문장만 보여주고 (1) 첫 문장이 누구·무엇 얘기인지 세우는가 (2) 끝이
    착지하는가 (3) 이음새마다 가리키는 대상이 남아 있는가 (4) 들어낸 뒤 이어 읽어도 말이 되는가만 묻는다."""
    blocks: list[str] = []
    for i, c in enumerate(cuts):
        s, e = int(c["start"]), int(c["end"])
        issue = str(c.get("_issue") or "").strip()
        before = _REPAIR_BEFORE if issue else _REFINE_BEFORE  # 수선은 설정을 찾아 더 앞까지 본다
        lo, hi = max(0, s - before), min(len(sentences) - 1, e + _REFINE_AFTER)
        win = format_sentences(sentences[lo: hi + 1])
        skips = ", ".join(f"S{a}~S{b}" for a, b in _skips_of(c)) or "없음"
        issue_line = (
            f"- **처음 보는 사람이 막힌 지점(반드시 해결)**: {issue}\n"
            "  → 그 인물·대상·사연의 가운데를 세우는 문장이 창 안에 있으면 start를 그 문장으로 옮기거나 그 문장을 뺀 skip을 되돌려라.\n"
            "    길이가 넘치면 대신 반복·해설을 빼라. 창 안에서 해결할 수 없으면 그대로 둬라.\n"
        ) if issue else ""
        blocks.append(
            f"### 컷 {i}\n- 장면: {c.get('scene','')}\n- 명제: {c.get('thesis','')}\n{issue_line}- 현재 start=S{s}, end=S{e}, core=S{c['core']}, "
            f"skip={skips}, 남는 길이={_eff_dur(sentences, s, e, _skips_of(c)):.0f}초\n{win}"
        )
    return f"""너는 교회 쇼츠 편집자다. 1차로 고른 컷들을 **하나씩** 다시 본다 — 전체 설교가 아니라 그 컷의 앞뒤 전사본만 보고,
사람이 영상 하나를 만들 때 하듯 시작·끝·이음새를 확인한다. 컷의 소재·명제는 바꾸지 않는다(그건 1차가 정했다).

컷마다 아래를 순서대로 확인하고 필요한 곳만 고쳐라:
1. **시작(start)**: 첫 문장만 듣고 "누구/무엇 얘기인지" 아는가? 모르는데 바로 앞 문장(1~2개)이 그걸 세우면 start를 거기로
   옮겨라("천재 음악가 베토벤은 청력을 잃었어요" 없이 "음악가가 귀가 안 들린다는 건…"만 있으면 안 된다). 반대로 첫 문장이
   앞 화제의 꼬리·추임새·"그래서"뿐인 짧은 전환이면 다음 문장으로 옮겨라. 주어·설정 문장은 '소개'라서 빼는 게 아니다.
2. **끝(end)**: 마지막 문장이 명제의 착지(펀치라인·결론)인가? 중간에서 끊겼으면 결론 문장까지 늘리고, 착지 뒤에 "자 그러면/
   다음으로/새 이야기"가 붙었으면 착지에서 끊어라. 축복 공식("~되시기를", "축원합니다")으로 끝내지 마라.
3. **이음새(skip)**: 들어낸 자리마다 (a) 앞 문장이 말을 마쳤는가 (b) 뒤 문장이 가리키는 대상("그 사장님", "그 말씀")이 남은
   내용에 있는가 (c) 명제의 근거·반전·대사·`⏸` 공연 순간을 들어내지 않았는가. 하나라도 걸리면 그 skip을 버려라.
   조각은 4개 이하, "예."·"응." 한마디만 빼는 skip은 버려라(화면만 튄다). 뒤 문장의 **주어가 skip 안에서 사라졌으면**
   ("양은요." 를 빼고 "눈이 어두워 가지고…"로 이으면 누가 눈이 어두운지 모른다) 그 skip을 줄이거나 버려라.
4. **이어 읽기**: 남는 문장을 처음부터 끝까지 이어 읽어 "뭐가?/누가?/왜 갑자기?"가 한 군데라도 생기면 skip을 되돌려라.
   재미없는 해설이 8초 넘게 이어지고 그걸 빼도 위 (a)(b)(c)가 전부 괜찮을 때만 새 skip을 추가해도 된다. 길이는 {hard_max_sec:.0f}초 이내.
start·end·core·skip은 전부 **아래 창에 보이는 S번호**로만 적는다. core는 start~end 안에 있어야 한다. 고칠 게 없으면 그대로 적어라.

{chr(10).join(blocks)}

## 출력 형식
다른 설명 없이 JSON 배열만(```json 코드블록). 각 원소: {{"index": 컷 번호, "start": S번호(정수), "end": 정수, "core": 정수,
"skip": [[a,b],…] 또는 [], "note": "고친 이유 한 줄(없으면 빈 문자열)"}}"""


def refine_cuts(
    cuts: list[dict], sentences: list[Sentence], *, model: str, thinking_tokens: int, min_sec: float, max_sec: float,
    hard_max_sec: float, max_span_sec: float, timeout_sec: int = 600, on_progress=None,
) -> tuple[list[dict], list[dict]]:
    """2차 정밀 패스(한 번의 호출). 모델 답은 verify_and_fix를 다시 통과한 것만 받아들이고, 실패하면 원래 컷을 유지한다."""
    if not cuts:
        return cuts, []
    logs: list[dict] = []
    try:
        raw = _invoke_claude_json(
            build_refine_prompt(cuts, sentences, hard_max_sec), model=model, thinking_tokens=thinking_tokens,
            timeout_sec=timeout_sec, on_progress=on_progress, max_clips=len(cuts),
        )
    except QuotaExceededError:
        raise
    except Exception as exc:  # noqa: BLE001 - 정밀 패스 실패는 1차 결과로 간다
        print(f"[v2] 정밀 패스 실패(1차 컷 유지): {exc}", flush=True)
        return cuts, [{"error": str(exc)}]
    by_idx: dict[int, dict] = {}
    for r in raw:
        try:
            by_idx[int(r.get("index"))] = r
        except (TypeError, ValueError, AttributeError):
            continue
    out: list[dict] = []
    for i, c in enumerate(cuts):
        r = by_idx.get(i)
        if not r:
            out.append(c); continue
        cand = dict(c)
        for k in ("start", "end", "core"):
            if r.get(k) is not None:
                cand[k] = r[k]
        cand["skip"] = r.get("skip", c.get("skip"))
        try:
            same = (int(cand["start"]), int(cand["end"]), int(cand["core"]), _skips_of(cand)) == \
                   (int(c["start"]), int(c["end"]), int(c["core"]), _skips_of(c))
        except (TypeError, ValueError):
            same = True
        if same:
            out.append(c); logs.append({"index": i, "changed": False, "note": r.get("note", "")}); continue
        fixed, vlog = verify_and_fix(
            cand, sentences, min_sec, max_sec, hard_max_sec, max_span_sec=max_span_sec, trust_bounds=True,
        )
        # core가 1차와 다른 문장으로 옮겨졌으면(소재 변경) 받지 않는다 — 이 패스는 경계만 고친다.
        if fixed is None or int(fixed["core"]) != int(c["core"]) and abs(int(fixed["core"]) - int(c["core"])) > 2:
            out.append(c)
            logs.append({"index": i, "changed": False, "rejected": vlog or ["core 이동"], "note": r.get("note", "")})
            continue
        out.append(fixed)
        logs.append({"index": i, "changed": True, "from": [c["start"], c["end"], _skips_of(c)],
                     "to": [fixed["start"], fixed["end"], _skips_of(fixed)], "verify": vlog, "note": r.get("note", "")})
        print(f"[v2] 정밀 패스 컷{i}: S{c['start']}~S{c['end']} → S{fixed['start']}~S{fixed['end']} ({r.get('note','')})", flush=True)
    return out, logs


def merge_adjacent_cuts(
    cuts: list[dict], sentences: list[Sentence], hard_max_sec: float, gap_sec: float = _MERGE_GAP_SEC,
) -> tuple[list[dict], list[str]]:
    """한 흐름을 둘로 쪼갠 컷을 합친다(강한 쪽의 core·appeal을 유지).

    2026-09-18 실측(1GM): "우리를 보실 때 이뻐 죽겠어"(33초)와 "하나님이 버리셨느냐? 그럴 수
    없느니라"(34초)는 설정→반전→착지가 이어지는 하나의 흐름인데, '한 컷 = 명제 하나' 규칙 때문에
    모델이 둘로 나눠 냈고 각각은 훅이 죽은 반쪽이 됐다. 두 컷이 8초 이내로 붙어 있고, 앞 컷이
    축복·아멘 착지로 끝나지 않았으며(=생각이 아직 안 끝남), 합쳐도 상한 이내면 하나로 만든다.
    50% 이상 겹치는 컷은 같은 장면의 중복이라 여기서 합치지 않고 dedupe_cuts가 강한 쪽만 남긴다."""
    cuts = [dict(c) for c in cuts]
    log: list[str] = []

    def _t(c: dict) -> tuple[float, float]:
        return sentences[c["start"]].start, sentences[c["end"]].end

    changed = True
    while changed:
        changed = False
        for i in range(len(cuts)):
            for j in range(i + 1, len(cuts)):
                a, b = cuts[i], cuts[j]
                first, second = (a, b) if _t(a)[0] <= _t(b)[0] else (b, a)
                f0, f1 = _t(first); s0, s1 = _t(second)
                inter = max(0.0, min(f1, s1) - max(f0, s0))
                if inter / max(1e-6, min(f1 - f0, s1 - s0)) >= 0.5:
                    continue  # 중복 → dedupe 담당
                if s0 - f1 > gap_sec:
                    continue
                end_text = sentences[first["end"]].text
                if _STRONG_LANDING.search(end_text) or re.fullmatch(r"(>>\s*)?아멘[.!]?", end_text.strip()):
                    continue  # 앞 컷이 착지로 끝남 = 다른 생각
                # 두 컷 사이의 다리 문장에 대지 전환("마지막으로")·축복 착지·아멘이 있으면 다른 생각
                bridge = sentences[first["end"] + 1: second["start"]]
                if any(
                    _starts_with_structure_marker(x.text) or _STRONG_LANDING.search(x.text)
                    or re.fullmatch(r"(>>\s*)?아멘[.!]?", x.text.strip())
                    for x in bridge
                ):
                    continue
                new_start, new_end = first["start"], max(first["end"], second["end"])
                # 두 컷의 점프컷(skip)은 합집합으로 가져간다 — 길이는 skip을 들어낸 뒤 실제 남는 길이로 잰다.
                merged_skips = _merge_ranges(
                    [tuple(s) for s in (first.get("skip") or [])] + [tuple(s) for s in (second.get("skip") or [])]
                )
                if _eff_dur(sentences, new_start, new_end, merged_skips) > hard_max_sec:
                    # 합치면 넘칠 때: 뒤 컷의 핵심 문장 이후 가장 늦은 착지(축복·믿습니다·아멘)까지로 끝을 당겨
                    # 상한에 맞춘다(실측 1GM: 모델이 뒤 컷을 마지막 축복 기도까지 늘려 102초가 됐지만
                    # "…은혜 베푸신 줄 믿습니다. 아멘."에서 끊으면 77초로 한 흐름이 온전히 들어간다).
                    late_core = max(first["core"], second["core"])
                    trimmed = None
                    for cand in range(new_end - 1, late_core - 1, -1):
                        if _eff_dur(sentences, new_start, cand, merged_skips) > hard_max_sec:
                            continue
                        tx = sentences[cand].text
                        if _STRONG_LANDING.search(tx) or re.fullmatch(r"(>>\s*)?아멘[.!]?", tx.strip()):
                            trimmed = cand
                            break
                    if trimmed is None:
                        continue
                    new_end = trimmed
                merged = dict(a)  # 강한 쪽(a=i)의 core/appeal/thesis 유지
                merged["start"], merged["end"] = new_start, new_end
                merged["skip"] = [list(s) for s in _clip_skips(merged_skips, new_start, new_end)]
                if b.get("why"):
                    merged["why"] = f"{a.get('why', '')} + {b['why']}".strip(" +")
                log.append(
                    f"컷 S{a['start']}~S{a['end']} + S{b['start']}~S{b['end']} → S{new_start}~S{new_end} (한 흐름 병합)"
                )
                cuts[i] = merged
                del cuts[j]
                changed = True
                break
            if changed:
                break
    return cuts, log


# 남을 비판·경계·폭로하는 주제(이단·사이비·타종교·점쟁이…)의 표지어. 프롬프트에 "절대 제외"라고 써 놔도
# 모델은 이야기가 구체적이면 "재미"로 뽑아 올린다(실측 2026-09-20, 1GM: 기도원장 점쟁이/이단 클립과 몰몬경
# 금판 클립이 1·2위 — 사용자 "감동도 재미도 없구만"). 그래서 여기서 결정론적으로 거른다.
# 전사 오타까지 잡는다(몰몽경/몰경 = 몰몬경).
_POLEMIC_RE = re.compile(
    r"이단|사이비|몰몬|몰몽|몰경|신천지|여호와의\s*증인|통일교|안식교|구원파|하나님의\s*교회|점쟁이|무당|굿을|"
    r"혹세\s*무민|거짓\s*계시|거짓\s*선지자|미혹|교주|사교|포교"
)
_POLEMIC_MIN_SENTENCES = 2  # 컷 안에서 표지어가 든 문장이 이만큼이면 주제 자체가 타자 비판이다


def polemic_reason(cut: dict, sentences: list[Sentence]) -> str:
    """컷이 '남 비판·경계' 주제면 그 근거 문자열을, 아니면 빈 문자열을 돌려준다.

    판정: (a) 핵심 문장(core)·모델이 적은 장면/명제 요약에 표지어가 있거나,
          (b) 컷 본문에서 표지어가 든 문장이 2개 이상."""
    try:
        core = sentences[int(cut["core"])].text
        body = sentences[int(cut["start"]): int(cut["end"]) + 1]
    except (KeyError, TypeError, ValueError, IndexError):
        return ""
    m = _POLEMIC_RE.search(core)
    if m:
        return f"핵심 문장에 '{m.group(0)}'"
    for key in ("scene", "thesis"):
        m = _POLEMIC_RE.search(str(cut.get(key) or ""))
        if m:
            return f"{key}에 '{m.group(0)}'"
    hits = [s for s in body if _POLEMIC_RE.search(s.text)]
    if len(hits) >= _POLEMIC_MIN_SENTENCES:
        words = sorted({_POLEMIC_RE.search(s.text).group(0) for s in hits})
        return f"본문 {len(hits)}문장에 {'/'.join(words)}"
    return ""


def drop_polemic_cuts(cuts: list[dict], sentences: list[Sentence]) -> tuple[list[dict], list[str]]:
    """타자 비판 주제 컷을 제외한다. 전부 제외돼 후보가 1개 이하로 남으면(설교 자체가 그 주제)
    제외 대신 맨 뒤로 보내고 표시만 남긴다 — 결과 0개보다는 낫다."""
    kept, dropped, log = [], [], []
    for c in cuts:
        why = polemic_reason(c, sentences)
        if why:
            dropped.append({**c, "polemic": why})
            log.append(f"S{c['start']}~S{c['end']} 타자 비판 주제 제외 ({why})")
        else:
            kept.append(c)
    if len(kept) < 2 and dropped:
        log.append(f"남는 후보 {len(kept)}개 → 제외 대신 뒤로 보냄")
        kept = kept + dropped
    return kept, log


# 성경 인물 이야기가 주된 내용인 컷의 표지(2026-09-21 사용자: "성경 인물 이야기는 빼라. 성경 모르는 일반 대중에겐
# 베드로가 어디로 갔다 같은 내용은 공감이 안 된다 — 과감하게 버리고 일반적인 교훈을 뽑아라"). 프롬프트의
# '절대 제외'만으로는 모델이 이야기가 구체적이면 계속 뽑아 올리므로(이단 필터와 같은 실측) 여기서 결정론적으로
# 거른다. '예수/하나님/그리스도'는 인물 서사가 아니라 신앙 언어라 표지에서 뺀다. "요한복음 3장"처럼 책 이름
# 인용은 이야기가 아니므로 뒤에 복음/서/기/계시록이 붙으면 제외.
# 앞에 한글이 붙어 있으면 이름이 아니다 — "필요한/중요한"의 '요한', "자유다/이유다"의 '유다' 오탐 방지
# (2026-09-21 실측: 6.9천 조회수 '장바구니' 쇼츠가 "반드시 필요한 사람인데"의 '요한'으로 걸렸다).
_BIBLE_NAME_RE = re.compile(
    r"(?<![가-힣])(베드로|요나|모세|다윗|아브라함|아브람|요셉|바울|사울|엘리야|엘리사|야곱|이삭|솔로몬|노아|다니엘|에스더|룻|보아스|"
    r"기드온|삼손|여호수아|갈렙|사무엘|느헤미야|에스라|욥(?!바)|이사야|예레미야|에스겔|호세아|마리아|마르다|나사로|삭개오|"
    r"니고데모|유다|빌립|스데반|바나바|디모데|요한|야고보|안드레|막달라|골리앗|가룟|라합|므낫세|"
    r"히스기야|여로보암|르호보암|아합|이세벨|나아만|게하시|발람|미리암|아론|라헬|"
    # '제자들'은 뺐다: 특정 인물 서사가 아니라 일반 명사로 더 많이 쓰이고("우리도 제자들처럼"),
    # 4,338회로 검증된 쇼츠가 이것 때문에 제외됐다(2026-09-22).
    r"이스라엘\s*백성|바리새인|사두개인)(?!복음|서|기|계시록|일서|이서|삼서|전서|후서)"
)
_BIBLE_STORY_MIN_SENTENCES = 3
_BIBLE_STORY_MIN_RATIO = 0.30
_BIBLE_HOOK_SENTENCES = 2   # 클립의 첫 이 문장이 '훅'이다 — 여기서 인물이 나오면 시청자에겐 옛날이야기로 들린다


def bible_story_reason(cut: dict, sentences: list[Sentence]) -> str:
    """컷이 '성경 인물 이야기'가 주된 내용이면 근거 문자열을, 아니면 빈 문자열을 돌려준다.

    판정(2026-09-22 실측으로 재설계): **클립이 인물로 시작하는가**가 핵심이다.
      (a) 핵심 문장(착지 명제)에 인물 이름 → 인물 서사
      (b) 훅(남는 본문의 첫 2문장)에 인물 이름 → 시청자가 첫 3초에 옛날이야기로 인식
      (c) 남는 본문의 30% 이상, 3문장 이상에 인물 이름 → 내내 인물 이야기
    **모델이 쓴 요약문(scene/thesis)은 더 이상 보지 않는다.** 5,200회로 검증된 "아무것도 보이지 않을 때"가
    요약에 '요나'가 들어갔다는 이유로 제외됐다 — 실제 클립은 "도와줄 사람이 하나도 없는 상황"으로 시작하고
    요나는 근거로 잠깐 나올 뿐이었다(본문 비중 14%). 요약은 모델의 말일 뿐 시청자가 듣는 내용이 아니다."""
    try:
        core = sentences[int(cut["core"])].text
        runs = kept_runs(int(cut["start"]), int(cut["end"]), [tuple(s) for s in (cut.get("skip") or [])])
        body = [s for a, b in runs for s in sentences[a: b + 1]]
    except (KeyError, TypeError, ValueError, IndexError):
        return ""
    m = _BIBLE_NAME_RE.search(core)
    if m:
        return f"핵심 문장에 '{m.group(1)}'"
    for s in body[:_BIBLE_HOOK_SENTENCES]:
        m = _BIBLE_NAME_RE.search(s.text)
        if m:
            return f"훅에 '{m.group(1)}'"
    hits = [s for s in body if _BIBLE_NAME_RE.search(s.text)]
    if len(hits) >= _BIBLE_STORY_MIN_SENTENCES and len(hits) / max(1, len(body)) >= _BIBLE_STORY_MIN_RATIO:
        names = sorted({_BIBLE_NAME_RE.search(s.text).group(1) for s in hits})
        return f"본문 {len(hits)}/{len(body)}문장에 {'/'.join(names[:4])}"
    return ""


def drop_bible_story_cuts(cuts: list[dict], sentences: list[Sentence]) -> tuple[list[dict], list[str]]:
    """성경 인물 이야기 컷을 제외한다. 남는 후보가 1개 이하면(설교 전체가 인물 강해) 제외 대신 맨 뒤로 보내고
    표시만 남긴다 — 결과 0개보다는 낫다(점수 상한 30으로 항상 맨 아래)."""
    kept, dropped, log = [], [], []
    for c in cuts:
        why = bible_story_reason(c, sentences)
        if why:
            dropped.append({**c, "bible_story": why})
            log.append(f"S{c['start']}~S{c['end']} 성경 인물 이야기 제외 ({why})")
        else:
            kept.append(c)
    if len(kept) < 2 and dropped:
        log.append(f"남는 후보 {len(kept)}개 → 제외 대신 뒤로 보냄")
        kept = kept + dropped
    return kept, log


# 집단(성별·세대·지역 등)을 일반화하거나 사회 변화를 "성경/기독교 덕분"으로 돌리는 편향된 주장의 표지
# (2026-10-27 사용자: "여자가 학교 가게 된 가장 큰 이유 — 이런 편향된 주장은 앞으로는 싣지 마". 해당 컷은
# "여성 인권이 신장된 건 성경 때문 → 우리나라 여성들은 남자보다 배나 감사해야"). 프롬프트 금지만으로는 모델이
# "그 시절 어머니 세대가 멈춘다"며 뽑아 올리므로 이단·인물 필터와 같은 방식으로 결정론적으로 거른다.
# '여자가/남자가'는 이야기 속 인물("한 여자가 찾아왔어요")에도 쓰이므로 표지에서 뺐다.
_BIASED_RE = re.compile(
    r"(?<![가-힣])((?:여성|남성)(?:들)?(?:은|는|이라면|이란|일수록|보다)|여자들|남자들|신여성|남녀|가부장|인권|여성\s*상위|남존\s*여비|"
    r"기독교\s*(덕분|때문)|성경\s*때문에\s*그런|선교사들?\s*(덕분|때문|이\s*세운)|개화)"
)
_BIASED_MIN_SENTENCES = 2


def biased_claim_reason(cut: dict, sentences: list[Sentence]) -> str:
    """컷이 집단 일반화·사회 변화의 종교 공로화 주장이면 근거 문자열을, 아니면 빈 문자열을 돌려준다.
    판정은 polemic_reason과 같다: 핵심 문장·scene/thesis에 표지가 있거나, 남는 본문 2문장 이상에 표지."""
    try:
        core = sentences[int(cut["core"])].text
        runs = kept_runs(int(cut["start"]), int(cut["end"]), [tuple(s) for s in (cut.get("skip") or [])])
        body = [s for a, b in runs for s in sentences[a: b + 1]]
    except (KeyError, TypeError, ValueError, IndexError):
        return ""
    m = _BIASED_RE.search(core)
    if m:
        return f"핵심 문장에 '{m.group(1)}'"
    for key in ("scene", "thesis"):
        m = _BIASED_RE.search(str(cut.get(key) or ""))
        if m:
            return f"{key}에 '{m.group(1)}'"
    hits = [s for s in body if _BIASED_RE.search(s.text)]
    if len(hits) >= _BIASED_MIN_SENTENCES:
        words = sorted({_BIASED_RE.search(s.text).group(1) for s in hits})
        return f"본문 {len(hits)}문장에 {'/'.join(words)}"
    return ""


def drop_biased_cuts(cuts: list[dict], sentences: list[Sentence]) -> tuple[list[dict], list[str]]:
    """편향된 주장 컷을 제외한다. 남는 후보가 1개 이하면 제외 대신 맨 뒤로(점수 상한 30)."""
    kept, dropped, log = [], [], []
    for c in cuts:
        why = biased_claim_reason(c, sentences)
        if why:
            dropped.append({**c, "biased": why})
            log.append(f"S{c['start']}~S{c['end']} 편향된 주장 제외 ({why})")
        else:
            kept.append(c)
    if len(kept) < 2 and dropped:
        log.append(f"남는 후보 {len(kept)}개 → 제외 대신 뒤로 보냄")
        kept = kept + dropped
    return kept, log


def dedupe_cuts(cuts: list[dict], sentences: list[Sentence], overlap_ratio: float = 0.3) -> list[dict]:
    """겹치는 컷은 앞(강한) 것만 남긴다.

    기준 0.5→0.3 (2026-09-22 정답지 A/B): 0.5에서는 16초를 공유하는 두 후보(35초·82초)가 둘 다 살아남아
    검토 화면에 사실상 같은 소재가 두 장 떴다. 0.3으로 내려도 적중·커버는 그대로였다."""
    kept: list[dict] = []
    for c in cuts:
        a0, a1 = sentences[c["start"]].start, sentences[c["end"]].end
        dup = False
        for k in kept:
            b0, b1 = sentences[k["start"]].start, sentences[k["end"]].end
            inter = max(0.0, min(a1, b1) - max(a0, b0))
            if inter / max(1e-6, min(a1 - a0, b1 - b0)) >= overlap_ratio:
                dup = True; break
        if not dup:
            kept.append(c)
    return kept


# ---------------------------------------------------------------------------
# 4. 2차 패스 — 확정된 컷의 실제 대사만 보고 채점·캡션·키워드·제목 초안
# ---------------------------------------------------------------------------
FOLLOWABLE_GATE = 4    # 이해도(1~10)가 이 이하면 관문 탈락(점수 상한). 실측: 진짜 막히는 컷('송 집사' 소개 없음)은 4,
                       # 5는 받아쓰기 오탈자·사소한 빈칸 때문에 나오는 경계값(완결된 클리블랜드 일화 56점이 35로 떨어짐) → 5는 10% 감점만
FOLLOWABLE_SOFT = 5
FOLLOWABLE_CAP = 35    # 탈락 컷의 점수 상한(목록 맨 아래로)


def build_score_prompt(items: list[dict], extra_block: str = "") -> str:
    extra = f"\n{extra_block}\n" if extra_block else ""
    blocks = []
    for it in items:
        blocks.append(
            f"### 클립 {it['index']}{' (변형)' if it.get('variant') else ''} ({it['duration']:.0f}초, appeal={it['appeal']})\n"
            f"핵심 문장: {it['core_line']}\n대사 전문:\n{it['text']}\n"
        )
    return f"""너는 교회 쇼츠 편집자다. 아래 클립들은 이미 경계가 확정된 쇼츠 후보다(각각 설교자의 실제 대사 전문).
클립마다 세부 축 채점과 게시 정보를 만들어라. **점수는 이 날것 대사 그대로**에 매겨라 — 네가 정리한 줄거리가 아니라
실제로 들리는 말이 스크롤을 멈추는가로.

시청자는 **성경을 모르는 일반 대중까지** 포함한다. 성경 지식 없이도 자기 얘기로 들리는가가 모든 축의 전제다.
세부 축(1~10 정수): core_score(**쇼츠 요소의 세기** — 재미(웃음)·감동(실화·희생)·뜨끔(직격)·교훈(관점을 뒤집는
한마디)·위로 중 하나가 구체(장면·실화·대사·숫자·질문)와 함께 있고 명제로 착지하는가. 구체 없이 "~입니다" 선언만이면
5 이하, 뻔한 권면("기도하세요")도 5 이하, 관점을 뒤집는 일반적 교훈이면 장면이 없어도 7 이상 가능),
hook(첫 문장만 따로 읽고 멈추게 하는가 — 구체 상황·대사·질문·직격이면 높게, 교리 선언·배경 설명·연도·나열·중간을 툭 자른
느낌이면 3 이하), retention(전진감·죽은 구간 없음), emotion(웃음·뭉클·찔림·위로·"아, 그래서였구나"의 실제 반응 —
옳기만 하고 반응이 없으면 낮게), relatability("내 얘기" — 교회 안 다니는 사람도 그런가), payoff(끝이 힘 있게 착지),
quotability(스샷 떠 공유할 한 문장 — 그 줄만 떼어도 뜻이 서는 비유·반전·처방: "하나님은 자판기가 아닙니다",
"물을 채우면 공기는 빠져나갑니다"). 눈금: 5=쓸 만함, 7=이 설교의 손꼽는 대목, 8=잘 되는 채널 상위 클립 수준,
9~10=채널 1위감(드묾). 정직하게 — 약하면 낮게.
실측 보정(좋아요 1만+ 설교 쇼츠 58개): 장면·유머가 없어도 **통념을 뒤집고 + 오늘 할 수 있는 처방을 주고 + 비유 한 줄로 못
박는 직설 대목**은 core_score 7 이상이다. 반대로 실화가 아닌 가르침·해설 클립이 60초를 넘으면 retention은 6 이하(58개 중
51개가 60초 이내, 넘긴 쪽은 좋아요율이 3분의 2). 첫 문장이 "첫째는/두 번째는/오늘 본문은"이면 hook 3 이하.
주된 내용이 남(이단·사이비·타종교·다른 목회자·특정 집단)을 비판·경계·폭로하는 것이면 emotion·relatability·core_score
모두 3 이하 — 남 욕·경계는 흥미로워도 시청자 자신의 감정(웃음·뭉클·위로)이 아니고 공유되지 않는다.
주된 내용이 성경 인물의 행적 이야기(베드로가 어디로 갔다, 요나가 도망쳤다)면 relatability·core_score 4 이하 —
성경 모르는 시청자에겐 남의 옛날이야기다.

**followable(1~10) — 이해도 관문**: 이 설교를 한 번도 안 들은 사람이 **위 대사만** 듣고 "누가 · 무엇을 · 왜"를 따라올 수
있는가. ` … `는 편집으로 들어낸 자리다 — 그 자리를 건너뛰어도 말이 이어지는지 본다. 인물이 소개 없이 튀어나오거나("이 송
집사가"), 가리키는 대상이 없거나("그 노트를" — 무슨 노트?), 사연의 가운데(무슨 일이 있었는지)가 빠져 결말만 남았거나,
앞 얘기를 알아야 뜻이 통하면 4 이하. 조금 걸리지만 따라갈 수는 있으면 5~7. 처음부터 끝까지 막힘 없이 이해되면 8 이상.
5 이하면 confusing에 막히는 지점을 한 줄로. **대사는 자동 받아쓰기라 오탈자가 많다('해속장'=해수욕장, '보정'=보증) —
화면 자막은 따로 정확히 다시 받아쓰니 오탈자·뭉개진 낱말, 그리고 사실관계의 정확성(연도·몇 대 대통령)은 이해도에서 깎지 마라.
소리 내어 읽었을 때 뜻이 통하는지만 본다.**
**`【맨 앞 미리보기】 … ▶`**: 영상 맨 앞에 미리 한 번 틀어 주는 한마디(콜드 오픈)다. 시청자가 처음 듣는 말은 이것이므로
**hook은 이 한마디로 매긴다.** `▶` 뒤가 본편이고 그 한마디는 본편 제자리에서 한 번 더 나온다. 미리 들었을 때 무슨 말인지
모르겠거나, 결말을 다 말해 버려 끝까지 볼 이유가 사라지거나, 본편 첫 문장과 이어 듣기 어색하면 retention·followable에서 깎아라.
같은 클립이 미리보기가 있는 것과 없는 것 두 번 나올 수 있다 — 서로 비교하지 말고 각각 그 대사 그대로 매겨라.
(변형)이라고 표시된 클립은 점수 축과 followable·confusing만 출력한다(title·insight·caption·hashtags·keywords 생략).
title = 핵심 문장을 벤치마크 스타일로 다듬은 15~20자 구어체 한 줄(예: "기도하는 사람은 오염되지 않습니다").
insight = 이 클립이 시청자 삶의 어떤 문제에 어떻게 닿는가 한 줄. hashtags 3개.
caption = 게시글 두 줄(줄바꿈 \\n으로 구분). 첫 줄은 훅 한 문장. 둘째 줄은 **시청자가 댓글에 자기 얘기를 한 줄 쓰고 싶어지는
질문** — 이 클립 내용에서만 나올 수 있는 구체적인 질문("여러분은 '그때 안 돼서 다행이었다' 싶은 일이 있나요?")이어야 하고,
"여러분은 어떠신가요?"·"은혜 받으셨나요?" 같은 아무 영상에나 붙는 말, 예/아니오로 끝나는 질문, 훈계조는 쓰지 않는다.
keywords = 이 클립에 실제 등장하는 고유명사(성경 인물·지명·용어) 3~5개를 **올바른 철자**로(자막 정밀 전사의 철자
힌트로 쓴다. 전사본에 틀리게 적혀 있어도 바르게).
{extra}
{''.join(blocks)}
## 출력 형식
다른 설명 없이 아래 JSON 배열만(```json 코드블록). index는 위 클립 번호.
```json
[
  {{"index": 0, "core_score": 8, "hook": 7, "retention": 7, "emotion": 8, "relatability": 8, "payoff": 8, "quotability": 7,
    "followable": 8, "confusing": "",
    "title": "…", "insight": "…", "caption": "…",
    "hashtags": ["#설교","#은혜","#힐링"], "keywords": ["…"]}}
]
```
출력은 짧게 — 글자 수가 곧 대기시간이다.
"""


def _skips_of(cut: dict) -> list[tuple[int, int]]:
    return [(int(a), int(b)) for a, b in (cut.get("skip") or [])]


_NEXT_START_MARGIN_SEC = 0.0  # 실측: 다음 문장 실제 발화는 자막 시작보다 0.15초 먼저인 경우도 있어 여유를 두지 않는다


def _sentence_cut_end(sentences: list[Sentence], b: int) -> float:
    """문장 b 바로 뒤를 잘라낼 때의 끝 시각. 자동자막(롤링)은 단어 끝 시각이 다음 단어 위로 길게 겹쳐 문장 끝이
    다음 문장 시작보다 1~4초 늦다(실측 2026-10-04 IOSx: "나는 안 돼요." 끝 648.28 vs 다음 "나는 실패하고" 시작
    646.68) → 그대로 자르면 점프컷 조각마다 들어낸 문장의 첫마디("나는 실패하고")가 붙어 나왔다. 다음 문장 시작
    에서 끊는다."""
    e0 = float(sentences[b].end)
    if b + 1 < len(sentences):
        nxt = float(sentences[b + 1].start) + _NEXT_START_MARGIN_SEC
        if float(sentences[b].start) + 0.3 < nxt < e0:
            e0 = nxt
    return e0


def cut_keep_ranges(cut: dict, sentences: list[Sentence]) -> list[list[float]]:
    """컷의 남는 문장 구간을 절대초 [start, end] 목록으로. 자동자막 문장은 시각이 조금씩 겹치므로
    뒤 구간의 시작이 앞 구간의 끝보다 앞서면 밀어서 겹치지 않게 한다(렌더 select 필터는 겹침을 못 다룬다)."""
    out: list[list[float]] = []
    runs = kept_runs(int(cut["start"]), int(cut["end"]), _skips_of(cut))
    for k, (a, b) in enumerate(runs):
        e_over = _sentence_cut_end(sentences, b) if k + 1 < len(runs) else None
        for s0, e0 in _run_abs_ranges(sentences, a, b, e_over):  # 공연 공백은 앞 8초+끝 2초만(가운데 비움)
            if out and s0 < out[-1][1] + 0.05:
                s0 = out[-1][1] + 0.05
            if e0 - s0 > 0.1:
                out.append([round(s0, 3), round(e0, 3)])
    return out


# ---------------------------------------------------------------------------
# 4-1. 나열형 교훈(첫째·둘째·셋째) 전용 컷
# ---------------------------------------------------------------------------
# 사용자 요구(2026-09-27, "매우 중요"): 설교에서 "첫째, 둘째, 셋째"로 교훈이 나오면 그건 무조건 쇼츠에
# 넣는다. 단 재미없는 부분은 날려 알찬 60초 이내로. 일반 컷 규칙(한 컷=한 명제, 구조 표지로 시작 금지,
# 순서 표지 앞 skip 금지, 길면 앞부터 깎기)은 전부 이 구조를 쪼개거나 버리는 쪽으로 작동하므로,
# 나열은 결정론적으로 찾아내 별도 패스로 만들고 일반 검증·필터·중복제거를 거치지 않는다.
_ENUM_ORD = [
    (1, r"첫\s*째|첫\s*번\s*째"), (2, r"둘\s*째|두\s*번\s*째"), (3, r"셋\s*째|세\s*번\s*째"),
    (4, r"넷\s*째|네\s*번\s*째"), (5, r"다섯\s*째|다섯\s*번\s*째"),
]
# 순서 표지는 문장 어디에 있어도 센다 — 실측(2026-09-27, 설교 17편): "성령이 오시면 첫째 권능을 받아요",
# "전도의 원리 첫 번째는", "오늘 세 가지로 … 첫째는 뭐죠?"처럼 1번 항목은 문장 중간에서 나오는 게 보통이라
# 문장 첫머리만 보면 대부분 놓쳤다. 오탐은 '1→2→3 순서로 이어질 것'과 아래 명사 수식 제외로 거른다.
_ENUM_BOUND = r"(?:^|(?<=[\s,.?!>]))"
# "둘째 아들"·"첫째 날"·"세 번째 주일" 같은 명사 수식은 나열이 아니다.
_ENUM_NOT = re.compile(
    r"^\s*(아들|딸|날|형|언니|오빠|누나|동생|아이|자녀|손자|손녀|며느리|사위|부인|아내|주일|주|시간|해|달|줄|칸|장|절|편지|권)"
    r"(?:[이가은는을를의에도과와]|\s|[.,?!]|$)"
)
_ENUM_LAST = re.compile(
    r"^(?:>>\s*)?(?:(?:자|그리고|또|이제)[,.]?\s+)?(마지막으로|마지막\s*(?:세|네|다섯)?\s*번째로?|끝으로)"
)
_ENUM_FIRST_FALLBACK = re.compile(r"^(?:>>\s*)?(?:자[,.]?\s+)?(먼저|우선)[,\s]")
ENUM_BUDGET_SEC = 58.0          # 편당 60초 이내(렌더 무음 제거로 더 줄지만 여유를 둔다)
ENUM_RIVAL_MARGIN = 5           # 나열 컷과 같은 대목을 쓴 일반 컷은 이만큼 더 높게 채점돼야 함께 남는다
_ENUM_MAX_GAP_SEC = 900.0       # 항목 사이 최대 간격(대지 설교는 항목 하나가 10분을 넘기도 한다)
# 2026-09-29 실신고 "나열 점프컷이 너무 에바(과하다)". 실측(IOSxqPI2nUc): 8분(S50~S131, 483초)짜리 2항목 나열을
# **한 문장씩 7개**(7.5초마다 점프, 원본의 11%만 남음)로 떼어 53초를 만들었다 — "첫 번째는 ~하나님입니다 →
# (5분 건너뜀) → 그런데 하나님께서는 이 연약한 한 여인의 손을 …(시스라·야엘 소개는 잘림) → …". 목차 낭독이지
# 쇼츠가 아니다. 1GM도 같은 모양(708초→46초, 5조각). 벤치마크 점프컷은 원본의 40~88%를 남기고 조각 하나가
# '상황→대사→착지'다. 원인 3가지와 대책:
#   1) 프롬프트가 "표지 + 가장 선명한 1~2문장"을 요구 → 문장 한 줄씩 띄엄띄엄. → 항목마다 **연속 블록**(2~5문장,
#      12~22초)을 통째로 남기게 하고, 항목당 구간 ≤2(표지+블록). 성경 인물 줄거리는 통째로 건너뛰고 적용 대목을 잡는다.
#   2) 예산 58초가 항목 수와 무관 → 3항목이면 항목당 10초, 표지 말고는 남을 게 없다. → (2026-10-04) 항목마다
#      쇼츠 한 편으로 나눠 편당 58초.
#   3) 나열 패스는 일반 검증(_sanitize_skips)을 우회해 이음새 규칙이 하나도 안 걸렸다 → _enum_fix_seams:
#      단독 문장 조각 확장, 잘려나간 대상을 가리키는 시작 되돌리기, 안 끝난 문장으로 조각이 끝나면 늘리기.
_ENUM_MIN_BLOCK_SENTENCES = 2   # 표지가 아닌 조각의 최소 문장 수
_ENUM_MIN_BLOCK_SEC = 10.0      # 표지가 아닌 조각의 최소 길이
_ENUM_EXTEND_CAP = 3            # 조각을 앞/뒤로 늘릴 때 최대 문장 수


def _enum_number(text: str) -> int:
    """문장에 나오는 첫 순서 표지의 번호(1~5), 문장 첫머리 '마지막으로'면 -1, 없으면 0."""
    t = text.strip()
    best: tuple[int, int] | None = None  # (위치, 번호)
    for n, pat in _ENUM_ORD:
        for m in re.finditer(_ENUM_BOUND + r"(?:" + pat + r")", t):
            rest = t[m.end():]
            if not rest.startswith("로") and _ENUM_NOT.match(rest):
                continue
            if best is None or m.start() < best[0]:
                best = (m.start(), n)
            break
    if best:
        return best[1]
    if _ENUM_LAST.match(t):
        return -1
    return 0


def find_enumerations(sentences: list[Sentence]) -> list[tuple[list[int], bool]]:
    """'첫째 → 둘째 → (셋째…)'로 이어지는 항목 표지 문장 id 묶음들 (묶음, 1번 항목 표지를 찾았는가).
    1번은 전사에서 자주 뭉개지므로 '둘째 → 셋째'로 시작하는 묶음도 받고, 1번은 바로 앞의 '먼저'로
    보충하거나(찾으면) 못 찾으면 모델에게 찾게 한다."""
    groups: list[tuple[list[int], bool]] = []
    cur: list[int] = []
    last_n = 0

    def _close():
        if len(cur) < 2:
            return
        marks = list(cur)
        has_first = _enum_number(sentences[marks[0]].text) == 1
        if not has_first:
            # 2번 앞에서 "먼저 …"로 시작하는 문장을 1번으로 보충(2→3 간격 이내, 최소 5분)
            span = max(300.0, sentences[marks[1]].start - sentences[marks[0]].start)
            i = marks[0] - 1
            while i >= 0 and sentences[marks[0]].start - sentences[i].start <= span:
                if _ENUM_FIRST_FALLBACK.match(sentences[i].text.strip()):
                    marks.insert(0, i); has_first = True
                    break
                i -= 1
        groups.append((marks, has_first))

    for s in sentences:
        n = _enum_number(s.text)
        if n == 0:
            continue
        gap_ok = bool(cur) and s.start - sentences[cur[-1]].start <= _ENUM_MAX_GAP_SEC
        if cur and gap_ok and n == last_n + 1:
            cur.append(s.idx); last_n = n
        elif cur and gap_ok and n == last_n and s.start - sentences[cur[-1]].start < 90:
            continue  # "첫째, 기도입니다. 첫째로 기도는…" 같은 되풀이
        elif cur and gap_ok and n == -1 and last_n >= 2 and len(cur) >= 2 and s.start - sentences[cur[-1]].start <= max(
            180.0, 1.5 * (sentences[cur[-1]].start - sentences[cur[0]].start) / (len(cur) - 1)
        ):  # 설교 맺음말의 "마지막으로 기도하겠습니다"를 항목으로 잘못 붙이지 않게 간격을 본다
            cur.append(s.idx); last_n += 1
            _close(); cur = []; last_n = 0
        elif n in (1, 2):
            _close(); cur = [s.idx]; last_n = n
        else:
            _close(); cur = []; last_n = 0
    _close()
    return groups


def _build_enum_prompt(
    sentences: list[Sentence], lo: int, hi: int, marks: list[int], budget: float, has_first: bool = True,
) -> str:
    base = 1 if has_first else 2
    mark_no = {m: k + base for k, m in enumerate(marks)}
    n_items = len(marks) + (0 if has_first else 1)
    first_note = "" if has_first else (
        "\n※ 1번 항목의 표지(첫째/첫 번째)는 전사에서 잡히지 않았다. ★항목2 앞에서 1번 항목이 시작되는 문장을\n"
        "  직접 찾아 \"first\"에 그 문장 id를 적고, 항목1 쇼츠는 그 문장부터 만든다.\n"
    )
    body = "\n".join(
        f"S{s.idx} [{_fmt_ts(s.start)}] ({s.end - s.start:.0f}초)"
        + (f" ★항목{mark_no[s.idx]}" if s.idx in mark_no else "") + f" {s.text}"
        for s in sentences[lo: hi + 1]
    )
    return f"""아래는 한국 교회 설교 전사본 일부다. 설교자가 교훈을 {n_items}가지로 나열한다(★항목 표시 문장이
각 항목의 시작).{first_note} **항목 하나당 쇼츠 한 편**, 총 {n_items}편을 **자르고 이어붙여** 만든다 — 첫째 교훈 한 편,
둘째 교훈 한 편, … 각 편의 남는 길이는 {budget:.0f}초 이내(티저 포함, 각 문장 앞 괄호가 그 문장 길이), 30초 이상.
각 편은 **따로 올라가는 독립 영상**이다: 시청자는 다른 편을 못 봤다. 시청자는 교회를 안 다니는 사람도 포함한 일반 대중.
너는 설교 요약자가 아니라 **쇼츠 편집자**다. 목표는 끝까지 보게 만드는 리듬이다.

## 재료 범위
항목 k 편은 ★항목k 문장부터 ★항목(k+1) 바로 앞 문장까지에서만 고른다(마지막 항목은 입력 끝까지, 1번 항목은 ★표지
**바로 앞에 붙은** 같은 화제의 질문·문제 제기만 써도 된다). 한 항목이 짧으면 그 안의 부연을 더 살려 30초 이상을 채운다.

## 한 편의 편집 설계도 — 구간은 편당 **최대 3개**(표지 / 본 블록 / 착지)
1) teaser(콜드 오픈, 선택): 그 편 맨 앞에 **미리 한 번 틀어 줄** 1~2문장(연속, 3~8초). 그 항목에서 가장 "어, 내
   얘기다" 싶은 질문·대사·자기고백. 본편 제자리에서도 한 번 더 나온다. 그 자체로 뜻이 통하는 훅이어야 한다:
   서술·해설 문장, "그/이 ○○"·접속어·순서 표지로 시작하거나 성경 인물 이름이 든 문장은 안 된다. 애매하면 null.
2) ★표지 문장(항목 이름). 이름이 없으면("둘째로요.") 바로 뒤 이름 문장까지. 이름 뒤 해설이 장면으로 바로 이어지면
   표지와 본 블록을 **한 구간으로 붙여라**.
3) 본 블록 **하나**(연속 20~40초, 5~12문장): 그 항목에서 가장 살아 있는 **장면 한 덩어리** — 청중에게 던지는 질문과
   답, "나는 ~해" 같은 대사 재연, 일상 예시, 반문. 블록 **안에서는 자르지 마라**: 앞 문장이 뒤 문장의 전제("무엇을
   듣느냐?" → "학교에서 선생님에게서 뭘 들으면…")인 경우가 많아 중간을 들어내면 뜻이 끊긴다.
   그 장면은 **★표지가 말한 교훈을 보여 주는 장면**이어야 한다. 표지 바로 뒤에 붙여 들었을 때 "그래서 이 얘기를
   하는구나"가 돼야지, "첫째는 약속을 믿어야 합니다" 뒤에 약속과 상관없는 딴 얘기가 나오면 안 된다. 범위 안에서 가장
   웃긴·센 대목이 표지와 무관하면 **쓰지 마라**(그 대목은 다른 쇼츠가 따로 가져간다) — 표지와 이어지는 것 중 가장
   살아 있는 것을 고른다.
   punch = 그 편에서 가장 센 문장. 블록은 펀치에서 끝낸다(펀치 뒤 부연은 자른다).
4) landing(선택, 연속 1~5문장): 그 항목을 묶는 착지 — 결단·뒤집는 한 줄, 또는 "이렇게 물어보십시오. ~? ~? ~?"
   같은 질문 목록이면 **목록 끝까지**(축복 공식은 쓰지 마라). **영상의 마지막 문장은 landing이거나 punch여야 한다.**
   본 블록과 착지 사이가 짧으면(1~2문장) 건너뛰지 말고 이어 붙여라.

## 금지
- 점프를 많이 뛰는 것. 한두 문장짜리 조각을 여기저기서 뽑아 잇기(목차 낭독이 되고 뜻이 뚝뚝 끊긴다). 건너뛰는 건
  성경 낭독·인물 줄거리·딴 예화처럼 **통째로 덜어낼 수 있는 덩어리**뿐이다.
- 표지 앞의 딴 화제(앞 항목의 예화·도입부의 다른 이야기)로 영상을 여는 것.
- 성경 인물 줄거리(인물 이름이 나오는 서사, 본문 낭독, 시대 배경)는 **통째로** 건너뛰고 적용 대목을 잡아라.
  단 "이 사람이 누굽니까? 군인 아닙니다. 평범한 가정주부입니다"처럼 이름 없이도 통하는 반문은 장면으로 쓸 수 있다.
- 이단·타종교·점쟁이·특정 집단 비판 대목, 정치·국가·전쟁 이야기, 성별·집단 일반화·"성경 덕분에 사회가 바뀌었다" 주장.
- 이음새: 각 구간의 마지막 문장은 끝난 문장이고, 구간 첫 문장이 잘려나간 대상을 가리키는 "그 ○○/이 ○○"로
  시작하면 안 된다(대상이 나오는 앞 문장부터 시작).

입력:
{body}

출력은 반드시 ```json ... ``` 코드블록 안의 JSON 배열(원소 하나)만:
[{{"first": 1번 항목 시작 문장 id,
  "items": [{{"n": 항목 번호, "teaser": [첫 id, 끝 id] 또는 null, "keep": [[첫 id, 끝 id], ...],
             "punch": id, "landing": [첫 id, 끝 id] 또는 null, "core": 핵심 문장 id,
             "thesis": "이 항목의 교훈 한 줄", "why": "편집 의도 한 줄"}}, ... 항목 {n_items}개 순서대로]}}]
keep은 그 편에 남길 문장 구간(양끝 포함, 표지·블록·착지 전부, 티저는 제자리 문장으로 포함) 목록, 시간순.
id는 위 S 번호(숫자만). 출력은 짧게.
※ ★표시가 설교자의 교훈·요점 나열이 아니라 단순 서수(사진 번호, 사건 순서, 인용문 속 "둘째도 겸손")라면
  컷을 만들지 말고 [{{"not_enum": true}}] 만 출력하라."""


def _runs_of(ids: set[int]) -> list[tuple[int, int]]:
    """문장 id 집합 → 연속 구간(inclusive) 목록, 시간순."""
    s = sorted(ids)
    runs: list[tuple[int, int]] = []
    for i in s:
        if runs and runs[-1][1] == i - 1:
            runs[-1] = (runs[-1][0], i)
        else:
            runs.append((i, i))
    return runs


def _enum_fix_seams(
    keep_ids: set[int], marks: list[int], sentences: list[Sentence], lo: int, hi: int, log: list[str],
    punches: set[int] | None = None, landing: set[int] | None = None,
) -> set[int]:
    """나열 컷의 조각(연속 구간)들에 일반 컷과 같은 이음새 규칙을 결정론적으로 적용한다(2026-09-29).
      · 표지가 아닌 조각이 한 문장/10초 미만이면 뒤로 늘린다(한 줄씩 떼어 온 '목차 낭독' 방지).
      · 조각의 첫 문장이 잘려나간 대상을 가리키면("그 여인", "이 사람") 대상이 나오는 앞 문장까지 되돌린다.
        못 되돌리면 표지 없는 조각은 버린다.
      · 조각의 마지막 문장이 안 끝났으면(쉼표·접속형 어미) 끝나는 문장까지 늘린다.
    표지 문장은 순서 표지("둘째는…")로 시작하는 게 정상이므로 그 검사만 면제한다."""
    keep = set(keep_ids)
    mark_set = set(marks)
    punches = set(punches or ())
    anchors = punches | set(landing or ())

    def _dur(a: int, b: int) -> float:
        return sentences[b].end - sentences[a].start

    def _run_has_mark(a: int, b: int) -> bool:
        return any(a <= m <= b for m in marks)

    # (0) 성경 인물 줄거리 조각 버리기(2026-09-29 사용자: "성경 인물 세부 이야기는 가급적 생략"). 표지 없는 조각의
    #     절반 이상 문장에 인물 이름이 나오면 줄거리다 — 이름을 모르는 시청자에겐 소음. 예산은 _enum_fill_budget이 채운다.
    for a, b in _runs_of(keep):
        if _run_has_mark(a, b) or b - a + 1 < 2:
            continue
        named = sum(1 for i in range(a, b + 1) if _BIBLE_NAME_RE.search(sentences[i].text))
        if named * 2 >= b - a + 1:
            keep.difference_update(range(a, b + 1))
            log.append(f"조각 S{a}~S{b} 버림: 성경 인물 줄거리({named}/{b - a + 1}문장에 인물 이름)")
            continue
        # 남 비판·경계 대목("그거 점쟁이지 뭐예요", 이단·몰몬)은 일반 컷에서 제외하는 것과 같은 이유로 블록에서도 뺀다
        pm = next((_POLEMIC_RE.search(sentences[i].text) for i in range(a, b + 1)
                   if _POLEMIC_RE.search(sentences[i].text)), None)
        if pm:
            keep.difference_update(range(a, b + 1))
            log.append(f"조각 S{a}~S{b} 버림: 남 비판·경계 표지어 '{pm.group(0)}'")

    for _ in range(3):  # 늘리기/되돌리기가 서로를 건드릴 수 있어 몇 번 돌려 안정시킨다
        changed = False
        runs = _runs_of(keep)
        for k, (a, b) in enumerate(runs):
            # (1) 표지 없는 단독 조각 → 늘리기. 펀치·착지로 끝나는 조각은 뒤로 늘리면 펀치 뒤 부연이 붙고(실측
            #     2026-10-04: "나는 경험이 부족해서 안 된다." 뒤에 축원 문장이 붙어 나열이 잘림) 착지는 그 자체로
            #     한 줄이면 충분하다 → 펀치 조각은 앞(설정)으로 늘리고, 착지 한 줄은 그대로 둔다.
            short = b - a + 1 < _ENUM_MIN_BLOCK_SENTENCES or _dur(a, b) < _ENUM_MIN_BLOCK_SEC
            if not _run_has_mark(a, b) and short and b in anchors:
                if b in punches:
                    floor = runs[k - 1][1] + 1 if k > 0 else lo
                    na = a
                    while (a - na < _ENUM_EXTEND_CAP and na - 1 >= floor and (na - 1) not in mark_set
                           and (b - na + 1 < _ENUM_MIN_BLOCK_SENTENCES or _dur(na, b) < _ENUM_MIN_BLOCK_SEC)):
                        na -= 1
                    if na < a:
                        keep.update(range(na, a)); changed = True
                        log.append(f"펀치 조각 S{a}~S{b} 짧음 → 설정 S{na}부터로 늘림")
                        a = na
            elif not _run_has_mark(a, b) and short:
                nb = b
                while (nb - b < _ENUM_EXTEND_CAP and nb + 1 <= hi
                       and (nb - a + 1 < _ENUM_MIN_BLOCK_SENTENCES or _dur(a, nb) < _ENUM_MIN_BLOCK_SEC)):
                    nb += 1
                if nb > b:
                    keep.update(range(b + 1, nb + 1)); changed = True
                    log.append(f"조각 S{a}~S{b} 한 줄뿐 → S{nb}까지 늘림")
                    b = nb
            # (2) 첫 문장이 잘려나간 대상을 가리킴 → 앞으로 되돌리기
            if k > 0 and a not in mark_set:
                pa, pb = runs[k - 1]
                kept_before = " ".join(sentences[i].text for i in sorted(keep) if i < a)
                na = a
                why = _seam_problem(sentences[pb], sentences[na], kept_before)
                steps = 0
                while why and steps < _ENUM_EXTEND_CAP and na - 1 > pb:
                    na -= 1; steps += 1
                    why = _seam_problem(sentences[pb], sentences[na], kept_before)
                if not why and na < a:
                    keep.update(range(na, a)); changed = True
                    log.append(f"조각 S{a} 시작이 잘린 대상을 가리켜 S{na}부터로 되돌림")
                elif why and not _run_has_mark(a, b):
                    keep.difference_update(range(a, b + 1)); changed = True
                    log.append(f"조각 S{a}~S{b} 버림: {why}")
                    continue
            # (3) 마지막 문장이 안 끝남 → 뒤로 늘리기. 중간 조각은 질문으로 끝나도 되지만(이음새 규칙과 동일)
            #     클립의 맨 끝 조각이 질문으로 끝나면 답 없이 끝나는 것이라 안 끝난 것으로 본다.
            is_last = k == len(runs) - 1

            def _open(t: str, last: bool = is_last) -> bool:
                return _is_incomplete(t) and (last or not t.endswith("?"))

            bt = sentences[b].text.strip()
            # 모델이 펀치·착지로 찍은 수사 의문문은 답 없이 끝나는 게 아니라 그 자체가 끝이다(위 _RHETORICAL_Q).
            if _open(bt) and not (b in anchors and _is_rhetorical_question(bt)):
                nb = b
                while nb - b < _ENUM_EXTEND_CAP and nb + 1 <= hi:
                    nb += 1
                    if not _open(sentences[nb].text.strip()):
                        break
                if nb > b and not _open(sentences[nb].text.strip()):
                    keep.update(range(b + 1, nb + 1)); changed = True
                    log.append(f"조각 끝 S{b} 미완('…{bt[-10:]}') → S{nb}까지 늘림")
        if not changed:
            break
    return keep


# 2026-10-28 실신고 "첫째·둘째·셋째 교훈 왜 이리 점프컷을 많이 뛰냐, 의미가 뚝뚝 끊긴다". 실측(ZxqNWy2N6FY):
# 모델이 항목마다 한두 문장짜리 조각 4개를 3~7분 범위에 흩뿌렸다(첫째 편 S38-39|S43|S52-53|S78, 둘째 편 4조각 = 원본의
# 11%). 1편은 표지 앞 딴 화제(담배 얘기 "왜 그렇게 살아요?")로 열었고, "학교에서 선생님에게서 뭘 들으면"은 바로 앞
# "무엇을 듣느냐"를 들어내 뜻이 안 통했다. 결정론 단계엔 조각 수 상한도, 짧은 틈 메우기도 없었다 → _enum_consolidate.
_ENUM_MAX_PIECES = 3            # 편당 조각 상한(표지 / 본 블록 / 착지)
_ENUM_SMALL_GAP_SENTENCES = 2   # 이 이하 문장만 건너뛰는 틈은 메운다(그 정도 점프는 얻는 것 없이 문맥만 끊는다)
_ENUM_SMALL_GAP_SEC = 10.0


def _enum_consolidate(
    keep_ids: set[int], mark: int, sentences: list[Sentence], log: list[str],
    anchors: set[int] | None = None, max_pieces: int = _ENUM_MAX_PIECES,
) -> set[int]:
    """나열 편 한 개의 조각을 '표지 / 본 블록 / 착지' 수준으로 정리한다(2026-10-28).
      · 표지 앞 조각은 표지와 붙어 있을 때만 남긴다 — 떨어진 앞 조각은 대개 앞 화제(예화·이전 항목)다.
      · 2문장·10초 이하의 틈은 메운다.
      · 조각이 max_pieces를 넘으면 표지·앵커(펀치·착지)가 없는 조각부터, 짧은 것부터 버린다. 다 앵커면 가장 싼 틈을 메운다."""
    keep = set(keep_ids)
    anchors = set(anchors or ())
    runs = _runs_of(keep)
    mrun = next(((a, b) for a, b in runs if a <= mark <= b), None)
    for a, b in runs:
        if b < mark and mrun and a < mrun[0]:
            if b + 1 != mrun[0]:
                keep.difference_update(range(a, b + 1))
                log.append(f"표지 앞 떨어진 조각 S{a}~S{b} 버림(앞 화제로 열지 않게)")
    for _ in range(20):
        runs = _runs_of(keep)
        changed = False
        for (a1, b1), (a2, b2) in zip(runs, runs[1:]):
            n_gap = a2 - b1 - 1
            sec = sentences[a2].start - sentences[b1].end
            if n_gap <= _ENUM_SMALL_GAP_SENTENCES and sec <= _ENUM_SMALL_GAP_SEC:
                keep.update(range(b1 + 1, a2)); changed = True
                log.append(f"짧은 틈 S{b1 + 1}~S{a2 - 1}({n_gap}문장) 메움")
                break
        if changed:
            continue
        if len(runs) <= max_pieces:
            break

        def _dur(r: tuple[int, int]) -> float:
            return sentences[r[1]].end - sentences[r[0]].start

        free = [r for r in runs if not (r[0] <= mark <= r[1]) and not any(r[0] <= i <= r[1] for i in anchors)]
        if free:
            a, b = min(free, key=_dur)
            keep.difference_update(range(a, b + 1))
            log.append(f"조각 {len(runs)}개 > {max_pieces} → 앵커 없는 조각 S{a}~S{b}({_dur((a, b)):.0f}초) 버림")
        else:
            (b1, a2) = min(((r1[1], r2[0]) for r1, r2 in zip(runs, runs[1:])),
                           key=lambda g: sentences[g[1]].start - sentences[g[0]].end)
            keep.update(range(b1 + 1, a2))
            log.append(f"조각 {len(runs)}개 > {max_pieces}, 전부 앵커 → 가장 짧은 틈 S{b1 + 1}~S{a2 - 1} 메움")
    return keep


_ENUM_FILL_SLACK_SEC = 4.0      # 예산에 이만큼도 못 미치면 블록을 늘려 채운다
# 2026-10-28: 모델이 고른 편이 이미 이만큼이면 채우지 않는다. 남는 예산을 억지로 채우면 블록이 새 예화 첫 문장("몇 년
# 전에 위암 수술을 받은 친구 목사를…")이나 앞 인물 이야기 꼬리("히브리서를 그렇게 많이 읽고 갔다고…")까지 번졌다.
_ENUM_FILL_TRIGGER_SEC = 32.0
# 새 예화·일화를 여는 문장 — 블록 끝에 붙이면 이야기가 시작만 하고 다음 점프로 끊긴다
_ANECDOTE_START = re.compile(
    r"^(?:>>\s*)?(?:몇\s*(?:년|달|주|일)\s*전|지난\s*(?:주|해|달|번|주간)|얼마\s*전|예전에|옛날에|한\s*번은|어느\s*날|"
    r"[가-힣A-Za-z]+(?:와|과)\s*그의\s*(?:친구|아내|가족))")
_ENUM_BLOCK_MAX_SEC = 40.0      # 블록 하나가 이보다 길어지게는 안 늘린다(2026-10-28: 26→40, 본 블록 하나 20~40초 설계)
_ENUM_FILL_CAP = 4              # 블록당 최대 늘리는 문장 수


def _enum_fill_budget(
    keep_ids: set[int], marks: list[int], sentences: list[Sentence], hi: int, budget: float, log: list[str],
    lo: int = 0, punches: set[int] | None = None,
) -> set[int]:
    """모델이 예산을 크게 남기면(2026-09-29 실측: 58초 예산에 43초, 블록마다 13초) 각 블록을 한 문장씩
    돌아가며 늘려 예산을 채운다 — "나는 나이가 적어, 가진 게 없어, 말을 잘 못해"에서 끊긴 나열을 "실력이 없어,
    경험이 부족해"까지 잇는 식. 표지만 있는 조각은 모델이 일부러 점프한 것이라 안 늘리고, 착지(축원·아멘)로
    끝난 블록, 다음 문장이 순서 표지·구조 표지·추임새면 멈춘다.
    2026-10-04: 펀치(punches)로 끝나는 블록은 뒤로 늘리면 펀치 뒤 부연이 붙어 '펀치 → 다음 표지' 리듬이 죽는다
    → 그런 블록은 **앞으로**(설정 쪽으로) 늘린다. 같은 항목 안에서만, 이음새가 자연스러울 때만."""
    keep = set(keep_ids)
    mark_set = set(marks)
    punches = set(punches or ())
    grown: dict[int, int] = {}  # 조각 시작 → 늘린 문장 수

    def _total() -> float:
        return sum(sentences[b].end - sentences[a].start for a, b in _runs_of(keep))

    def _item(i: int) -> int:
        return sum(1 for m in marks if m <= i)

    if _total() >= min(budget - _ENUM_FILL_SLACK_SEC, _ENUM_FILL_TRIGGER_SEC):
        return keep
    progressed = True
    while progressed:
        progressed = False
        runs = _runs_of(keep)
        for k, (a, b) in enumerate(runs):
            if all(i in mark_set for i in range(a, b + 1)):
                continue  # 표지만 있는 조각
            if b in punches:
                key = runs[k][0]
                prv = a - 1
                if (prv < lo or prv in keep or a in mark_set or _item(prv) != _item(a)
                        or grown.get(key, 0) >= _ENUM_FILL_CAP
                        or sentences[b].end - sentences[a].start >= _ENUM_BLOCK_MAX_SEC):
                    continue
                t = sentences[prv].text.strip()
                if _FILLER_ONLY.match(t) or _enum_number(t) != 0 or _BIBLE_NAME_RE.search(t):
                    continue
                if k > 0:
                    pb = runs[k - 1][1]
                    kept_before = " ".join(sentences[i].text for i in sorted(keep) if i < prv)
                    if prv - 1 > pb and _seam_problem(sentences[pb], sentences[prv], kept_before):
                        continue
                if _total() + (sentences[a].start - sentences[prv].start) > budget:
                    continue
                keep.add(prv); grown[prv] = grown.pop(key, 0) + 1; progressed = True
                log.append(f"펀치 블록 S{a}~S{b} → S{prv}부터로 설정 보강(예산 채움)")
                continue
            last = sentences[b].text.strip()
            # 질문으로 끝난 블록은 답이 다음 문장에 있으니 길이·횟수 상한을 넘어서라도 한 문장 더 잇는다
            question = last.endswith("?")
            if not question and (grown.get(a, 0) >= _ENUM_FILL_CAP
                                 or sentences[b].end - sentences[a].start >= _ENUM_BLOCK_MAX_SEC):
                continue
            if _STRONG_LANDING.search(last) or re.fullmatch(r"(>>\s*)?아멘[.!]?", last):
                continue
            nxt = b + 1
            if nxt > hi or nxt in keep:
                continue
            t = sentences[nxt].text.strip()
            if _FILLER_ONLY.match(t) or _enum_number(t) != 0 or _STRUCT_START.match(t):
                continue
            # 착지 뒤에 이어지는 성경 인물 이야기("창세기 39장을 보면 요셉이…")로 늘려 예산을 써 버리면, 끝 다듬기가
            # 그걸 도로 걷어내 정작 본 블록은 못 늘린다(2026-10-28 첫째 편 42초)
            if _BIBLE_NAME_RE.search(t) or _POLEMIC_RE.search(t) or _ANECDOTE_START.match(t):
                continue
            if _total() + (sentences[nxt].end - sentences[b].end) > budget:
                continue
            keep.add(nxt); grown[a] = grown.get(a, 0) + 1; progressed = True
            log.append(f"블록 S{a}~S{b} → S{nxt}까지 늘려 예산 채움")
    return keep


def _fit_enum_keep(
    keep_ids: set[int], marks: list[int], sentences: list[Sentence], budget: float, log: list[str],
    extra_protected: set[int] | None = None, punches: set[int] | None = None,
) -> set[int]:
    """모든 항목 표지 포함을 강제하고, 합계가 budget을 넘으면 가장 긴 항목의 꼬리부터 덜어낸다.
    덜어낸 뒤 조각 끝이 안 끝난 문장이면 그 문장도 같이 덜어낸다(이음새 유지).
    extra_protected: 표지 외에 덜어내면 안 되는 문장(핵심 문장, thesis·why의 구체어가 든 문장) —
    2026-09-29 사용자 "건너뛰기할 때 핵심도 건너뛴다"에 대한 결정론적 보호.
    punches(항목별 펀치 문장)도 보호하고, 펀치가 있는 항목은 펀치 뒤 부연 → 펀치 앞 설정의 머리 순으로 덜어낸다
    (2026-10-04: 꼬리부터 깎으면 블록 끝의 펀치가 먼저 잘려 '설명만 듣다 다음 표지로' 넘어갔다)."""
    punches = set(punches or ())
    protected: set[int] = set(extra_protected or ()) | punches
    for m in marks:
        protected.add(m)
        # "둘째로요." 처럼 표지만 있고 항목 이름이 없으면 다음 문장까지 보호한다.
        if len(re.sub(r"\s", "", sentences[m].text)) < 10 and m + 1 < len(sentences):
            protected.add(m + 1)
    missing = protected - keep_ids
    if missing:
        log.append("누락 항목 표지 강제 포함: " + ",".join(f"S{i}" for i in sorted(missing)))
    keep = set(keep_ids) | protected
    keep = {i for i in keep if i in protected or not _FILLER_ONLY.match(sentences[i].text.strip())}

    def _block(i: int) -> int:  # 문장이 속한 항목(도입=0, k번째 항목=k)
        return sum(1 for m in marks if m <= i)

    def _total() -> float:  # 실제 keep_ranges와 같은 셈: 연속 문장 묶음마다 첫 시작~끝 끝
        ids = sorted(keep)
        tot, a = 0.0, None
        for k, i in enumerate(ids):
            a = i if a is None else a
            if k + 1 == len(ids) or ids[k + 1] != i + 1:
                tot += sentences[i].end - sentences[a].start
                a = None
        return tot

    while _total() > budget:
        by_block: dict[int, float] = {}
        for i in keep:
            by_block[_block(i)] = by_block.get(_block(i), 0.0) + sentences[i].end - sentences[i].start
        victim = None
        for b in sorted(by_block, key=lambda b: -by_block[b]):
            cands = [i for i in keep if _block(i) == b and i not in protected]
            if cands:
                # 항목은 꼬리(부연)부터, 도입(b=0)은 머리부터 — 도입은 1번 항목에 붙은 문장이 이어짐을 살린다
                victim = min(cands) if b == 0 else max(cands)
                bp = [p for p in punches if p in keep and _block(p) == b]
                if b > 0 and bp:
                    after = [i for i in cands if i > max(bp)]
                    # 펀치 뒤 부연이 없으면 펀치 앞 설정의 머리(표지 바로 뒤 문장 쪽)부터
                    # 단, 청중에게 던지는 질문("혹시 자신을 너무 작게 생각하지 않습니까?")은 설정의 훅이라 뒤로 미룬다
                    head = [i for i in cands if not sentences[i].text.strip().endswith("?")] or cands
                    victim = max(after) if after else min(head)
                break
        if victim is None:
            log.append(f"표지 문장만으로 {_total():.0f}초 — 더 줄일 수 없음")
            break
        keep.discard(victim)
        log.append(f"S{victim} 덜어냄(길이 초과)")
        # 꼬리를 덜어낸 조각의 새 끝이 안 끝난 문장이면 그것도 덜어낸다 — 안 그러면 "…인데" 하고 점프한다
        j = victim - 1
        while j in keep and j not in protected and _is_incomplete(sentences[j].text.strip()) \
                and (j == max(keep) or not sentences[j].text.strip().endswith("?")):
            keep.discard(j)
            log.append(f"S{j} 덜어냄(앞 문장이 미완으로 남아)")
            j -= 1
    return keep


_ENUM_TEASER_MIN_SEC = 2.0
_ENUM_TEASER_MAX_SEC = 9.0
# 티저가 '훅'인 신호: 질문 / 1인칭 고백 / 청중에게 직접 말 걸기 / 반전·부정 펀치. 이 중 하나도 없는 서술문
# ("사람을 지으시고 그 코에 생기를 불어넣어서 생명이 되었잖아요")은 맨 앞에 틀어 봐야 궁금하지 않고, 25초 뒤에
# 같은 장면이 또 나와 정지 화면처럼 보인다(2026-10-27 "맨 앞 스틸컷 불필요").
_TEASER_HOOK_RE = re.compile(
    r"(\?$|(?:^|\s)(?:나는|내가|나도|나한테|저는|제가|저도|나의|내\s)|여러분|당신|너희|"
    r"(?:아닙니다|아니에요|아니죠|안\s*됩니다|못\s*합니다|없습니다|없어요|않습니다|않아요)[.!]?$|"
    r"(?:^|\s)(?:왜|어떻게|무엇|뭐가|누가)\s)")


def _is_hook_line(text: str) -> bool:
    return bool(_TEASER_HOOK_RE.search((text or "").strip()))


def _enum_teaser(ids: set[int], sentences: list[Sentence], log: list[str]) -> tuple[int, int] | None:
    """콜드 오픈 티저(영상 맨 앞에 미리 한 번 틀어 줄 1~2문장)를 검증한다(2026-10-04 사용자: "나열을 재밌게,
    자르기랑 이어붙이기로"). 맥락 없이 맨 앞에 나오므로 그 자체로 뜻이 통해야 한다 — 지시어·접속어 시작, 성경
    인물 이름, 순서 표지, 비판 대목, 안 끝난 문장(질문은 허용: 질문 티저는 그 자체로 훅)은 거부."""
    if not ids:
        return None
    a, b = min(ids), max(ids)
    if b - a > 1:
        b = a + 1
    dur = _sentence_cut_end(sentences, b) - sentences[a].start
    texts = [sentences[i].text.strip() for i in range(a, b + 1)]
    first, last = texts[0], texts[-1]
    why = ""
    if not (_ENUM_TEASER_MIN_SEC <= dur <= _ENUM_TEASER_MAX_SEC):
        why = f"길이 {dur:.1f}초"
    elif _FILLER_ONLY.match(first) or _CONNECTOR_START.match(first) or _enum_number(first) != 0:
        why = "추임새·접속어·순서 표지로 시작"
    elif _DEMONSTRATIVE_REF.match(first) and not _DEMONSTRATIVE_IDIOM.match(first):
        why = "지시어로 시작(맥락 없이는 뜻이 안 통함)"
    elif any(_BIBLE_NAME_RE.search(t) or _POLEMIC_RE.search(t) for t in texts):
        why = "성경 인물 이름·비판 대목"
    elif _is_incomplete(last) and not last.endswith("?"):
        why = "안 끝난 문장"
    elif not any(_is_hook_line(t) for t in texts):
        why = "훅이 아닌 서술문(질문·고백·말 걸기·반전 없음)"
    if why:
        log.append(f"티저 S{a}~S{b} 거부: {why}")
        return None
    return a, b


def _enum_trim_tail(
    keep: set[int], marks: list[int], anchors: set[int], sentences: list[Sentence], log: list[str],
) -> set[int]:
    """영상의 마지막 문장은 마지막 펀치나 착지여야 한다 — 마지막 조각에서 그 뒤에 붙은 부연(채우기·이음새 보정으로
    늘어난 "~라는 것입니다", 같은 말 반복)을 걷어낸다. 앵커가 질문으로 끝나면 답이 뒤에 있으니 두지 않는다."""
    if not keep:
        return keep
    runs = _runs_of(keep)
    a, b = runs[-1]
    inside = [i for i in anchors if a <= i <= b]
    if not inside:
        return keep
    e = max(inside)
    et = sentences[e].text.strip()
    if e >= b or any(e < m <= b for m in marks) or (_is_incomplete(et) and not _is_rhetorical_question(et)):
        return keep
    out = set(keep) - set(range(e + 1, b + 1))
    log.append(f"마지막 조각을 펀치/착지 S{e}에서 끝냄(S{e + 1}~S{b} 부연 걷어냄)")
    return out


# 이 설교자의 낭독 유도 멘트: 대지마다 화면의 제목을 회중과 함께 읽는다 — "첫째는 읽어 보시죠." "첫째 시작."
# "하나님의 약속을 믿어야 합니다."(실측 nOUez83I-qY·1jRnbkxEOgI). 쇼츠에선 앞 두 마디가 죽은 시간이고, 편의 첫 문장이
# "첫째는 읽어 보시죠"라 훅 점수가 2점이었다. 표지 문장이 유도 멘트뿐이면 표지째 빼고 제목 문장부터 시작한다.
_READ_CUE = re.compile(
    r"(합독|봉독|읽어\s*보시겠|읽어\s*보시죠|읽어\s*봅시다|읽어\s*보겠습니다|읽어\s*보실까요|읽어\s*보세요|같이\s*읽|따라서?\s*합니다|따라\s*합시다"
    r"|(?:^|\s)시작[.!]?$)"
)


def _enum_drop_read_cues(keep: set[int], m: int, rb: int, sentences: list[Sentence], log: list[str]) -> set[int]:
    def _cue(i: int) -> bool:
        return bool(_READ_CUE.search(sentences[i].text.strip()))

    # 표지 바로 뒤에 따라붙은 유도 멘트·낭독 시작("… 다 같이 합독해 보시겠어." / "시작 …")은 표지가 멀쩡해도 뺀다
    tail = [i for i in range(m + 1, min(rb, m + 2) + 1) if i in keep and _cue(i)]
    if tail and m in keep and not _cue(m):
        log.append(f"낭독 유도 멘트 S{tail[0]}~S{tail[-1]} 제거")
        return keep - set(tail)
    if m not in keep or not _cue(m):
        return keep
    # 표지 뒤 3문장 안에서 유도 멘트가 아닌 첫 문장 = 화면 제목을 읽는 문장(그 편의 명제)
    title = next((i for i in range(m + 1, min(rb, m + 3) + 1) if not _cue(i) and len(sentences[i].text.split()) >= 2), None)
    if title is None:
        return keep
    dropped = [i for i in range(m, title) if i in keep]
    out = (keep - set(dropped)) | {title}
    log.append(f"낭독 유도 멘트 S{m}~S{title - 1} 제거 → 제목 문장 S{title} '{sentences[title].text[:24]}'부터")
    return out


_ORDINAL_KO = ["첫째", "둘째", "셋째", "넷째", "다섯째"]


def enum_rival_drops(scores: list[int], enum_rival: dict[int, int], margin: int = ENUM_RIVAL_MARGIN) -> set[int]:
    """나열 컷과 같은 대목을 쓴 일반 컷 가운데 버릴 자리 번호. enum_rival: 일반 컷 자리 → 겹치는 나열 컷 자리.
    일반 컷이 나열 컷보다 margin 이상 높게 채점됐을 때만 남기고, 나열 컷은 언제나 남는다."""
    return {i for i, k in enum_rival.items()
            if 0 <= i < len(scores) and 0 <= k < len(scores) and scores[i] < scores[k] + margin}


def build_enumeration_cuts(
    sentences: list[Sentence], model: str = "", thinking_tokens: int = 4096,
    timeout_sec: int = 600, budget: float = ENUM_BUDGET_SEC, max_groups: int = 2,
    hard_max_sec: float = 90.0,
) -> tuple[list[dict], list[dict]]:
    """나열 묶음의 **항목마다 컷 하나**(첫째 교훈 한 편, 둘째 한 편 …)를 만든다. (컷들, 디버그 로그)
    2026-10-04 사용자: "첫째 교훈 한 편, 둘째 한 편, 셋째 한 편 해야지 누가 하나로 다 몰라고 했냐" — 예전엔 묶음
    전체를 컷 하나로 압축했다. 각 컷은 일반 컷과 같은 모양(core/start/end/skip) + enum=True, enum_index/enum_items.
    budget은 편당 남는 길이 상한(티저 포함)."""
    cuts: list[dict] = []
    logs: list[dict] = []
    for marks, has_first in find_enumerations(sentences)[:max_groups]:
        marks = list(marks)
        n_items = len(marks) + (0 if has_first else 1)
        log: list[str] = [("" if has_first else "(1번 표지 없음) ") + "항목 표지: "
                          + " / ".join(f"S{m} {sentences[m].text[:20]}" for m in marks)
                          + f" / 편당 예산 {budget:.0f}초({n_items}편)"]
        lo = max(0, marks[0] - 12)
        if not has_first:  # 1번 항목을 모델이 찾을 수 있게 2→3 간격만큼 앞을 더 보여 준다
            back = max(240.0, sentences[marks[1]].start - sentences[marks[0]].start)
            while lo > 0 and sentences[marks[0]].start - sentences[lo - 1].start <= back:
                lo -= 1
        hi = marks[-1]
        while hi + 1 < len(sentences) and hi - marks[-1] < 40 and sentences[hi + 1].start - sentences[marks[-1]].start < 240:
            hi += 1
        meta: dict = {}
        try:
            raw = _invoke_claude_json(
                _build_enum_prompt(sentences, lo, hi, marks, budget, has_first), model=model,
                thinking_tokens=thinking_tokens, timeout_sec=timeout_sec, max_clips=1,
            )
            meta = raw[0] if raw and isinstance(raw[0], dict) else {}
            if meta.get("not_enum"):
                log.append("모델 판정: 교훈 나열 아님 → 컷 안 만듦")
                print("[v2] 나열 컷: " + " / ".join(log), flush=True)
                logs.append({"marks": marks, "raw": meta, "log": log, "cuts": []})
                continue
        except QuotaExceededError:
            raise  # 한도 소진은 최소 구성으로 덮지 않는다 — 사용자에게 진짜 원인을 보여야 한다
        except Exception as exc:  # noqa: BLE001 - 모델이 실패해도 표지+직후 문장으로 최소 구성
            log.append(f"모델 실패 → 표지+직후 문장으로 구성: {exc}")
            meta = {}
        if not has_first:
            try:
                f0 = int(meta.get("first"))
                if lo <= f0 < marks[0]:
                    marks.insert(0, f0)
                    log.append(f"모델이 찾은 1번 항목: S{f0} {sentences[f0].text[:20]}")
            except (TypeError, ValueError):
                log.append("1번 항목을 찾지 못함 → 2번부터")
        base_no = 1 if (has_first or len(marks) == n_items) else 2
        items_meta = [it for it in (meta.get("items") or []) if isinstance(it, dict)]

        def _rng(r, ra: int, rb: int) -> set[int]:
            try:
                a, b = int(r[0]), int(r[1])
            except (TypeError, ValueError, IndexError, KeyError):
                return set()
            return set(range(max(ra, min(a, b)), min(rb, max(a, b)) + 1))

        group_cuts: list[dict] = []
        for k, m in enumerate(marks):
            no = base_no + k
            ra = lo if k == 0 else m  # 1번 편은 도입부 질문도 쓸 수 있다
            rb = marks[k + 1] - 1 if k + 1 < len(marks) else hi
            it = next((x for x in items_meta if str(x.get("n")) == str(no)), None)
            if it is None and len(items_meta) == len(marks):
                it = items_meta[k]
            it = it or {}
            ilog: list[str] = [f"[{_ORDINAL_KO[no - 1] if no <= 5 else no} 편] S{ra}~S{rb}"]
            keep_ids: set[int] = set()
            for r in it.get("keep") or []:
                keep_ids |= _rng(r, ra, rb)
            landing_ids = _rng(it.get("landing"), ra, rb)
            keep_ids |= landing_ids
            punches: set[int] = set()
            try:
                p = int(it.get("punch"))
                if ra <= p <= rb:
                    punches.add(p); keep_ids.add(p)
            except (TypeError, ValueError):
                pass
            if not keep_ids:  # 모델 실패·누락: 표지 + 직후 3문장
                keep_ids = set(range(m, min(rb, m + 3) + 1))
                ilog.append("모델 구성 없음 → 표지+직후 문장")
            try:
                core = int(it.get("core"))
                if not (ra <= core <= rb):
                    core = next(iter(punches), m)
            except (TypeError, ValueError):
                core = next(iter(punches), m)
            keep_ids.add(core)
            teaser = _enum_teaser(_rng(it.get("teaser"), ra, rb), sentences, ilog)
            body_budget = budget - (_sentence_cut_end(sentences, teaser[1]) - sentences[teaser[0]].start if teaser else 0.0)
            if teaser:
                keep_ids.update(range(teaser[0], teaser[1] + 1))  # 티저는 본편 제자리에서 한 번 더 나와야 회수된다
            keep = _enum_fix_seams(keep_ids, [m], sentences, ra, rb, ilog, punches=punches, landing=landing_ids)
            tease_keep = set(range(teaser[0], teaser[1] + 1)) if teaser else set()
            keep = _enum_consolidate(keep, m, sentences, ilog, anchors=punches | landing_ids | tease_keep)
            punches &= keep
            landing_ids &= keep
            if core not in keep:
                core = next(iter(punches), m)
            keep = _enum_fill_budget(keep, [m], sentences, rb, body_budget, ilog, lo=ra, punches=punches)
            key = _content_stems(" ".join(str(it.get(x) or "") for x in ("thesis", "why")))
            key_ids = {i for i in keep if key and sum(1 for t in key if t in sentences[i].text) >= 2}
            # 착지는 이음새 보정으로 늘어난 부분까지 통째로 보호한다 — "이렇게 물어보십시오. ~옳은가?"에서 뒤따르는
            # 질문 목록을 예산 때문에 덜어내 첫 질문에서 끊겼다(2026-10-28 둘째 편).
            landing_run: set[int] = set()
            if landing_ids:
                lr = next(((a, b) for a, b in _runs_of(keep) if a <= max(landing_ids) <= b), None)
                if lr:
                    landing_run = set(range(min(landing_ids), lr[1] + 1)) & keep
            keep = _fit_enum_keep(keep, [m], sentences, body_budget, ilog,
                                  extra_protected={core} | key_ids | landing_run | tease_keep, punches=punches)
            # 예산을 맞춘 **뒤**에 결론의 근거를 되살린다(예산 전에 하면 _fit_enum_keep이 도로 덜어낸다). 그래서 편이
            # 예산(58초)을 넘을 수 있지만 상한(hard_max_sec) 안이다 — 뜻이 통하는 쪽이 짧은 쪽보다 낫다(2026-10-27).
            keep, _bridged = _restore_bridges(keep, sentences, hard_max_sec, ilog)
            keep = _enum_consolidate(keep, m, sentences, ilog, anchors=punches | landing_ids | tease_keep)
            keep = _enum_trim_tail(keep, [m], punches | landing_ids, sentences, ilog)
            keep = _enum_drop_read_cues(keep, m, rb, sentences, ilog)
            ids = sorted(keep)
            if not ids:
                continue
            start, end = ids[0], ids[-1]
            skips = [(a + 1, b - 1) for a, b in zip(ids, ids[1:]) if b > a + 1]
            if core not in keep:
                core = m if m in keep else start
            ord_ko = _ORDINAL_KO[no - 1] if no <= 5 else f"{no}번째"
            cut = {
                "core": core, "start": start, "end": end, "skip": [list(x) for x in skips],
                "appeal": "교훈",
                "thesis": str(it.get("thesis") or sentences[m].text[:40]),
                "why": f"{ord_ko} 교훈({n_items}가지 중) — " + str(it.get("why") or ""),
                "enum": True, "enum_index": no, "enum_items": n_items,
            }
            if teaser and teaser[0] in keep and teaser[1] in keep:
                cut["teaser"] = list(teaser)
                ilog.append(f"콜드 오픈 티저: S{teaser[0]}~S{teaser[1]} '{sentences[teaser[0]].text[:24]}'")
            ilog.append(f"완성: S{start}~S{end}, {len(ids)}문장, {_eff_dur(sentences, start, end, skips):.0f}초"
                        + (f" + 티저 {budget - body_budget:.0f}초" if teaser else ""))
            log.extend(ilog)
            group_cuts.append(cut)
        print("[v2] 나열 컷: " + " / ".join(log), flush=True)
        cuts.extend(group_cuts)
        logs.append({"marks": marks, "raw": meta, "log": log, "cuts": group_cuts})
    return cuts, logs


# ---------------------------------------------------------------------------
# 5. 전체 흐름
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 6. 놓친 예화 되찾기 · 앞 사정 붙이기 (2026-12-29)
#
# 실측(CY3XYY7Dj-U 12/27 설교, 사람이 전사 전체와 대조): 1차 패스가 (a) 'AI 부정으로 만점 → 입학 취소 → 도자기 강도 시험'
# 예화(S275~S288, 58초, 혼자 서는 이야기)를 후보로 내지 않았고, (b) '난 너를 몰라' 컷을 "제가 이래 봬도…"(S298)에서
# 열어 누가 누구 앞에서 하는 말인지 알 수 없었다 — 그 장면을 세우는 "하나님 앞에 섰을 때… 너 누구냐?"(S289~S292)는
# 7문장 앞에 있었다. 둘 다 프롬프트 문구로는 반복해서 못 잡던 유형이라 구조로 푼다:
#   (a) 예화 시작 표지가 있는데 어느 컷에도 안 들어간 대목만 모아 '이 대목이 혼자 서는가'를 한 번 더 묻는다(재현율).
#   (b) 펀치 대목의 드문 낱말이 컷 앞쪽에서 먼저 나온 자리(= 설교자가 장면을 처음 세운 곳)를 찾아, 그 블록을 앞에 붙이고
#       사이를 들어낸 후보를 만든다. 원래 컷과 같은 채점 호출에서 나란히 재고, 더 나을 때만 바꾼다.
_ILLUSTRATION_START = re.compile(
    r"(최근에|얼마\s*전|며칠\s*전|지난\s*(?:주|해|달|번)|어느\s*날|한\s*번은|예전에|옛날에|몇\s*(?:년|달|주|일)\s*전|"
    r"어떤\s*(?:사람|분|집사|권사|장로|청년|학생|아이|엄마|아버지|부부|성도|목사|할머니|할아버지)|예를\s*들(?:어|면)|"
    r"제가\s*(?:아는|어렸을|젊었을|군대|전에|예전에|한번은)|우리\s*교회\s*(?:어떤|한)\s|뉴스|신문에|기사를|"
    r"라는\s*(?:영화|책|드라마)|실험을|연구\s*결과)")
_RECALL_HEAD_CHARS = 28        # 표지는 문장 머리에서만 본다(문장 중간의 '어떤 사람'은 예화 시작이 아니다)
_RECALL_WINDOW_SENTENCES = 16
_RECALL_WINDOW_SEC = 100.0
_RECALL_MIN_SEC = 20.0
_RECALL_MAX_WINDOWS = 6


def find_uncovered_illustrations(sentences: list[Sentence], cuts: list[dict]) -> list[tuple[int, int]]:
    """예화 시작 표지가 있는데 어느 컷의 구간에도 들지 않은 대목의 (첫 문장, 끝 문장) 창 목록."""
    covered: set[int] = set()
    for c in cuts:
        covered.update(range(int(c["start"]), int(c["end"]) + 1))
    n = len(sentences)
    out: list[tuple[int, int]] = []
    last_end = -1
    for i, s in enumerate(sentences):
        if i <= last_end or i in covered:
            continue
        if s.text.strip().endswith("?") or not _ILLUSTRATION_START.search(s.text[:_RECALL_HEAD_CHARS]):
            continue   # "청지기는 어떤 사람이에요?" 같은 물음은 예화 시작이 아니다
        j = i
        while (j + 1 < n and (j + 1) not in covered and j + 1 - i < _RECALL_WINDOW_SENTENCES
               and sentences[j + 1].end - s.start <= _RECALL_WINDOW_SEC):
            j += 1
        if sentences[j].end - s.start < _RECALL_MIN_SEC:
            continue
        out.append((i, j))
        last_end = j
        if len(out) >= _RECALL_MAX_WINDOWS:
            break
    return out


def build_recall_prompt(windows: list[tuple[int, int]], sentences: list[Sentence], hard_max_sec: float) -> str:
    blocks = []
    for k, (a, b) in enumerate(windows):
        lines = [f"S{s.idx} [{_fmt_ts(s.start)}] {s.text}" for s in sentences[a: b + 1]]
        before = " ".join(s.text for s in sentences[max(0, a - 2): a])
        blocks.append(f"### 대목 {k} (S{a}~S{b})\n(바로 앞 흐름: {before})\n" + "\n".join(lines))
    return f"""너는 설교 영상에서 쇼츠를 고르는 편집자다. 아래는 1차 선정에서 **후보로 뽑히지 않은** 대목들이다.
각 대목은 예화·비유·실화가 시작되는 자리다. 대목마다 "이 이야기가 설교를 처음 보는 사람에게 혼자서 통하는 쇼츠가 되는가"만
판단하라.

## 뽑는 기준
- 구체적인 사건·사물·사람이 있고(누가 무엇을 했다), 그 이야기가 대목 안에서 **끝까지** 간다(결과·반전·한 줄 정리).
- 앞 설교 내용을 몰라도 첫 문장부터 따라갈 수 있다.
- 남기는 길이는 20~{int(hard_max_sec)}초. 길면 skip으로 곁가지를 들어낸다.
## 뽑지 않는 것
- 한두 문장 스쳐 가는 예시, 결말 없이 다음 화제로 넘어가는 대목, 성경 본문 해설.
- 정치, 집단 일반화, 남(이단·타종교·특정 집단)을 비판·경계하는 이야기, 성경 인물의 행적이 주된 이야기.
- 시청자는 교회에 안 다니는 사람도 포함한 일반 대중이다.
뽑을 게 없으면 빈 배열이 정직한 답이다. 억지로 채우지 마라.

{chr(10).join(blocks)}

## 출력 형식
다른 설명 없이 JSON 배열만(```json 코드블록). 번호는 위 S번호의 정수만, 대목 범위를 벗어나지 마라. skip은 없으면 빈 배열.
```json
[
  {{"core": 123, "start": 118, "end": 131, "skip": [], "appeal": "재미 / 감동 / 뜨끔 / 교훈 / 위로 중 하나",
    "scene": "내용 한 줄(구체가 드러나게)",
    "thesis": "착지 문장을 전사본 표현 그대로",
    "why": "왜 이 대목에서 사람이 멈추는지 한 문장"}}
]
```
"""


def recall_missed_illustrations(
    sentences: list[Sentence], cuts: list[dict], model: str, thinking_tokens: int,
    min_sec: float, max_sec: float, hard_max_sec: float, max_span_sec: float | None = None,
    timeout_sec: int = 600,
) -> tuple[list[dict], list[dict]]:
    """어느 컷에도 안 들어간 예화 대목을 한 번 더 물어 검증을 통과한 컷만 돌려준다. (새 컷들, 로그)."""
    windows = find_uncovered_illustrations(sentences, cuts)
    if not windows:
        return [], []
    raw = _invoke_claude_json(
        build_recall_prompt(windows, sentences, hard_max_sec), model=model, thinking_tokens=thinking_tokens,
        timeout_sec=timeout_sec, max_clips=len(windows),
    )
    out: list[dict] = []
    log: list[dict] = [{"windows": [list(w) for w in windows]}]
    for rc in raw or []:
        try:
            a, b = int(rc["start"]), int(rc["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not any(wa <= a and b <= wb for wa, wb in windows):   # 창 밖으로 나간 답은 버린다(기존 컷과 겹친다)
            log.append({"raw": rc, "dropped": "대목 범위 밖"})
            continue
        cut, vlog = verify_and_fix(rc, sentences, min_sec, max_sec, hard_max_sec, max_span_sec=max_span_sec)
        if cut is None:
            log.append({"raw": rc, "dropped": "검증 탈락", "log": vlog})
            continue
        why = polemic_reason(cut, sentences) or bible_story_reason(cut, sentences) or biased_claim_reason(cut, sentences)
        if why:
            log.append({"raw": rc, "dropped": why})
            continue
        cut["recalled"] = True
        out.append(cut)
        log.append({"raw": rc, "fixed": cut, "log": vlog})
    return out, log


_ECHO_LOOKBACK_SENTENCES = 14
_ECHO_LOOKBACK_SEC = 100.0
_ECHO_MIN_GAP_SENTENCES = 3     # 이보다 가까우면 그냥 앞으로 늘리는 문제(정밀 패스·이해도 수선의 몫)
_ECHO_BLOCK_MAX_SEC = 28.0
_ECHO_GENERIC_KEYS = {"그러", "그래", "이러", "이렇", "그렇", "다시", "말하", "정말", "이건", "그건", "이게", "그게", "여러", "우리"}


def _echo_keys(text: str) -> set[str]:
    """낱말의 앞 두 글자 — '누구냐/누구야/누구'처럼 어미만 다른 같은 말을 하나로 본다."""
    return {st[:2] for st in _content_stems(text) if len(st) >= 2} - _ECHO_GENERIC_KEYS


# 일반 컷의 콜드 오픈(2026-12-29 "원본이 재미없어도 재밌게"). 벤치마크의 차이는 편집 기교가 아니라 첫 문장에서 났다
# (좋아요 1만+ 12개 중 7개가 공감 고백·호명·도발로 시작, 하위 채널은 3/3이 명제 선언·설정으로 시작). 그런데 이
# 설교자의 센 한마디는 거의 언제나 설정 **뒤**에 나온다 — 실측 2편 22컷의 hook 중앙값 5, 일반 컷 첫 문장이
# "17년 전입니다." "그런데 건기 때는 …" "어떤 사람이 사업을 하면서 …". 시작 문장을 뒤로 옮기면 설정이 빠져 이해가
# 막히므로(이해도 관문), 나열 컷에서 쓰던 콜드 오픈을 일반 컷에도 **후보로** 만든다: 핵심 한마디를 맨 앞에 미리 한 번
# 틀고 본편은 그대로. 채택은 채점이 한다 — 원래 컷과 나란히 재서 훅이 분명히 오르고 이해도가 안 떨어질 때만.
_COLD_OPEN_MIN_LEAD_SEC = 8.0   # 핵심 한마디가 이보다 일찍 나오면 미리 틀 이유가 없다
COLD_OPEN_MIN_HOOK_GAIN = 2     # 훅이 이만큼은 올라야 채택
COLD_OPEN_MIN_SCORE_GAIN = 3    # 총점도 이만큼은 올라야 채택(같은 문장이 두 번 나오는 값을 치른다)


def cold_open_variant(cut: dict, sentences: list[Sentence], hard_max_sec: float) -> dict | None:
    """일반 컷에 콜드 오픈(teaser)을 붙인 후보. 핵심 문장(±1문장)이 그 자체로 훅일 때만(_enum_teaser 검증:
    질문·고백·말 걸기·반전, 지시어·접속어·성경 인물 이름·안 끝난 문장 제외). 못 만들면 None."""
    if cut.get("enum") or cut.get("teaser") or cut.get("echo_setup"):
        return None
    try:
        start, end, core = int(cut["start"]), int(cut["end"]), int(cut["core"])
    except (KeyError, TypeError, ValueError):
        return None
    skips = _skips_of(cut)
    kept: list[int] = [i for a, b in kept_runs(start, end, skips) for i in range(a, b + 1)]
    kept_set = set(kept)
    if core not in kept_set:
        return None
    eff = _eff_dur(sentences, start, end, skips)
    for a, b in ((core, core), (core, core + 1), (core - 1, core)):
        if a not in kept_set or b not in kept_set or b >= end:   # 끝 문장(착지)을 미리 틀면 결말을 다 말해 버린다
            continue
        lead = sum(max(0.0, sentences[i].end - sentences[i].start) for i in kept if i < a)
        if lead < _COLD_OPEN_MIN_LEAD_SEC:
            continue
        t = _enum_teaser(set(range(a, b + 1)), sentences, [])
        if t is None:
            continue
        t_dur = _sentence_cut_end(sentences, t[1]) - sentences[t[0]].start
        if eff + t_dur > float(hard_max_sec):
            continue
        return {**cut, "teaser": [t[0], t[1]]}
    return None


def cold_open_wins(orig: dict, variant: dict) -> bool:
    """콜드 오픈 후보의 채점(variant)이 원래 컷(orig)보다 분명히 나은가: 훅 +2 이상, 이해도는 그대로 이상, 총점 +3 이상."""
    ho, hv = _num(orig.get("hook")), _num(variant.get("hook"))
    if ho is None or hv is None or hv < ho + COLD_OPEN_MIN_HOOK_GAIN:
        return False
    if (_num(variant.get("followable")) or 0) < (_num(orig.get("followable")) or 0):
        return False
    return compute_scores(variant)["score"] >= compute_scores(orig)["score"] + COLD_OPEN_MIN_SCORE_GAIN


def score_text(cut: dict, sentences: list[Sentence]) -> str:
    """채점기에 보여 줄 '실제로 들리는 대사'. 점프컷으로 들어낸 자리는 ' … ', 콜드 오픈은 맨 앞에 따로 표시한다
    (예전엔 나열 컷의 티저가 채점 대사에 없어서, 실제 영상은 질문으로 여는데 훅은 "첫째는 …" 표지로 매겨졌다)."""
    runs = kept_runs(int(cut["start"]), int(cut["end"]), _skips_of(cut))
    body = " … ".join(" ".join(x.text for x in sentences[a: b + 1]) for a, b in runs)
    tz = cut.get("teaser")
    if tz:
        head = " ".join(x.text for x in sentences[int(tz[0]): int(tz[1]) + 1])
        return f"【맨 앞 미리보기】 {head} ▶ {body}"
    return body


def echo_setup_variant(cut: dict, sentences: list[Sentence], hard_max_sec: float) -> dict | None:
    """펀치 대목의 드문 낱말이 컷보다 앞에서 먼저 나온 블록을 앞에 붙이고 사이를 들어낸 후보. 없으면 None.

    설교자는 장면을 먼저 한 번 세우고("하나님 앞에 섰을 때… 너 누구냐?"), 다른 말을 하다가, 다시 돌아와 그 장면을
    길게 재연하며 친다("너 누구야? 난 너를 몰라"). 1차 패스는 재연만 잘라 오므로 장면이 빠진다."""
    if cut.get("enum"):
        return None
    start, end, core = int(cut["start"]), int(cut["end"]), int(cut["core"])
    skips = _skips_of(cut)
    kept = {k for a, b in kept_runs(start, end, skips) for k in range(a, b + 1)}
    punch_keys: set[str] = set()
    for k in range(max(start, core - 2), min(end, core + 1) + 1):
        if k in kept:
            punch_keys |= _echo_keys(sentences[k].text)
    if not punch_keys:
        return None
    df: dict[str, int] = {}
    for s in sentences:
        for key in _echo_keys(s.text):
            df[key] = df.get(key, 0) + 1
    rare_max = max(4, int(len(sentences) * 0.015))
    rare = {k for k in punch_keys if df.get(k, 0) <= rare_max}
    if not rare:
        return None
    hit = None
    for j in range(start - _ECHO_MIN_GAP_SENTENCES, max(-1, start - _ECHO_LOOKBACK_SENTENCES - 1), -1):
        if j < 0 or sentences[start].start - sentences[j].start > _ECHO_LOOKBACK_SEC:
            break
        if _echo_keys(sentences[j].text) & rare:
            hit = j
            break
    if hit is None:
        return None
    # 메아리가 이어진 문장들을 한 블록으로(바로 앞 문장도 펀치의 드문 낱말을 갖고 있으면 포함).
    j0 = hit
    while j0 > 0 and hit - j0 < 2 and _echo_keys(sentences[j0 - 1].text) & rare:
        j0 -= 1
    # 낱말 하나만 겹치는 건 우연이다(실측 오탐: '살아'·'맡은'·'않습' 한 낱말) — 블록 전체에서 드문 낱말 2개 이상.
    block_keys: set[str] = set()
    for k in range(j0, hit + 1):
        block_keys |= _echo_keys(sentences[k].text)
    if len(block_keys & rare) < 2:
        return None
    echo0 = j0
    # 블록의 머리: 접속어로 시작하거나 앞 문장이 안 끝난 문장이면 그 앞 문장부터(최대 3문장).
    for _ in range(3):
        if j0 <= 0:
            break
        if _CONNECTOR_START.match(sentences[j0].text.strip()) or _is_incomplete(sentences[j0 - 1].text):
            j0 -= 1
        else:
            break
    # 블록의 꼬리: 물음으로 끝나거나 3초 안 되는 짧은 문장이면 그 답·결과 한 문장까지.
    j1 = hit
    hs = sentences[hit]
    if j1 + 1 < start - 1 and (hs.text.strip().endswith("?") or hs.end - hs.start < 3.0):
        j1 += 1
    if start - 1 - j1 < 2:   # 들어낼 게 2문장도 안 되면 점프컷으로 얻는 게 없다
        return None
    new_skips = sorted(skips + [(j1 + 1, start - 1)])
    # 길이 상한을 넘으면 머리를 한 문장씩 덜어 본다(메아리 문장 자체는 남긴다).
    while j0 < echo0 and (sentences[j1].end - sentences[j0].start > _ECHO_BLOCK_MAX_SEC
                          or _eff_dur(sentences, j0, end, new_skips) > float(hard_max_sec)):
        j0 += 1
    if sentences[j1].end - sentences[j0].start > _ECHO_BLOCK_MAX_SEC:
        return None
    if _eff_dur(sentences, j0, end, new_skips) > float(hard_max_sec):
        return None
    kept_before = " ".join(s.text for s in sentences[j0: j1 + 1])
    if _seam_problem(sentences[j1], sentences[start], kept_before):
        return None
    return {**cut, "start": j0, "skip": [list(x) for x in new_skips], "echo_setup": [j0, j1]}


def select_highlights_v2(
    transcript: Transcript,
    min_clips: int,
    max_clips: int,
    min_duration_sec: float,
    max_duration_sec: float,
    hard_max_duration_sec: float,
    model: str = "",
    score_model: str = "sonnet",
    thinking_tokens: int = 8192,
    score_thinking_tokens: int = 1024,
    extra_block: str = "",
    timeout_sec: int = 900,
    on_progress=None,
    debug_path=None,
    max_span_sec: float = 180.0,
    refine_pass: bool = True,
    refine_thinking_tokens: int = 4096,
    score_extra_block: str = "",
    repair_with_model: bool = False,
) -> list[Clip]:
    """max_span_sec: 점프컷(skip)을 들어내기 전 원본 구간의 상한. 남는 길이는 hard_max_duration_sec 이내여야 한다.
    debug_path가 있으면 1차 원시 컷·검증 로그·병합 결과를 JSON으로 남긴다(선정 품질 불만이
    왔을 때 '모델이 뭘 줬고 검증이 뭘 바꿨는지'를 사후에 볼 수 있게 — 예전엔 아무것도 안 남았다)."""
    sentences = build_sentences(transcript)
    if not sentences:
        return []
    print(f"[v2] 문장 재조립: {len(transcript.segments)}조각 → {len(sentences)}문장", flush=True)

    def _prog(lo: float, hi: float):
        def f(frac: float, msg: str) -> None:
            if on_progress:
                on_progress(lo + (hi - lo) * max(0.0, min(1.0, frac)), msg)
        return f

    # --- 나열 컷은 전사본만 있으면 되므로 1차 패스와 **동시에** 돌린다(2026-12-29). 예전엔 1차→정밀→되찾기 뒤에 줄 서서
    # 기다렸다 — 실측(nOUez83I-qY, 호출 합계 127초) 중 19초가 그 대기였다. 결과는 아래 원래 자리에서 받아 쓴다.
    # 호출 수·토큰은 그대로라 비용과 한도 소진은 같다. 1차가 실패해 함수가 끝나면 이 스레드는 버려진다(daemon).
    enum_box: dict = {}

    def _enum_job() -> None:
        try:
            enum_box["result"] = build_enumeration_cuts(
                sentences, model=model, budget=min(ENUM_BUDGET_SEC, float(max_duration_sec) - 2.0),
                hard_max_sec=float(hard_max_duration_sec),
            )
        except BaseException as exc:  # noqa: BLE001 - 원래 자리에서 다시 던지거나 기록한다
            enum_box["error"] = exc

    enum_thread = threading.Thread(target=_enum_job, daemon=True, name="v2-enum-cuts")
    enum_thread.start()

    # --- 1차: 명제 지도 + 컷
    prompt1 = build_thesis_cut_prompt(
        sentences, transcript.duration_sec, min_clips, max_clips, extra_block,
        hard_max_sec=hard_max_duration_sec, max_span_sec=max_span_sec,
    )
    raw_cuts = _invoke_claude_json(
        prompt1, model=model, thinking_tokens=thinking_tokens, timeout_sec=timeout_sec,
        on_progress=_prog(0.0, 0.7), max_clips=max_clips,
    )
    print(f"[v2] 1차 패스: 컷 {len(raw_cuts)}개", flush=True)

    # --- 검증·보정
    fixed: list[dict] = []
    verify_logs: list[dict] = []
    for i, rc in enumerate(raw_cuts):
        cut, log = verify_and_fix(
            rc, sentences, min_duration_sec, max_duration_sec, hard_max_duration_sec, max_span_sec=max_span_sec,
        )
        if log:
            print(f"[v2] 검증 컷{i}: " + " / ".join(log), flush=True)
        verify_logs.append({"raw": rc, "fixed": cut, "log": log})
        if cut is not None:
            fixed.append(cut)
    fixed, merge_log = merge_adjacent_cuts(fixed, sentences, hard_max_duration_sec)
    for m in merge_log:
        print(f"[v2] 병합: {m}", flush=True)
    # --- 2차 정밀 패스: 컷 하나씩 앞뒤만 다시 보고 시작·끝·이음새를 확인(사람이 하나씩 만들 때 하는 그 단계)
    refine_log: list[dict] = []
    if refine_pass and fixed:
        if on_progress:
            on_progress(0.60, "컷마다 앞뒤를 다시 읽고 경계를 다듬는 중...")
        fixed, refine_log = refine_cuts(
            fixed, sentences, model=model, thinking_tokens=refine_thinking_tokens,
            min_sec=min_duration_sec, max_sec=max_duration_sec, hard_max_sec=hard_max_duration_sec,
            max_span_sec=max_span_sec, on_progress=_prog(0.60, 0.70),
        )
        fixed, merge_log2 = merge_adjacent_cuts(fixed, sentences, hard_max_duration_sec)
        merge_log = merge_log + merge_log2
    fixed, polemic_log = drop_polemic_cuts(fixed, sentences)
    for m in polemic_log:
        print(f"[v2] 주제 필터: {m}", flush=True)
    fixed, bible_log = drop_bible_story_cuts(fixed, sentences)
    for m in bible_log:
        print(f"[v2] 인물 이야기 필터: {m}", flush=True)
    fixed, biased_log = drop_biased_cuts(fixed, sentences)
    for m in biased_log:
        print(f"[v2] 편향 주장 필터: {m}", flush=True)
    fixed = dedupe_cuts(fixed, sentences)
    # --- 놓친 예화 되찾기: 예화 시작 표지가 있는데 어느 컷에도 안 든 대목만 한 번 더 묻는다(없으면 호출도 없다).
    recall_log: list[dict] = []
    try:
        if on_progress:
            on_progress(0.69, "후보에서 빠진 예화가 있는지 다시 보는 중...")
        recalled, recall_log = recall_missed_illustrations(
            sentences, fixed, model=model, thinking_tokens=refine_thinking_tokens,
            min_sec=min_duration_sec, max_sec=max_duration_sec, hard_max_sec=hard_max_duration_sec,
            max_span_sec=max_span_sec,
        )
        if recalled:
            before_n = len(fixed)
            fixed = dedupe_cuts(fixed + recalled, sentences)   # 기존 컷이 앞이라 겹치면 기존 컷이 남는다
            print(f"[v2] 놓친 예화 되찾기: {len(fixed) - before_n}개 추가 "
                  + ", ".join(f"S{c['start']}~S{c['end']}" for c in fixed if c.get("recalled")), flush=True)
    except QuotaExceededError:
        raise
    except Exception as exc:  # noqa: BLE001 - 되찾기 실패로 기존 선정을 잃지 않는다
        print(f"[v2] 놓친 예화 되찾기 실패: {exc}", flush=True)
    # 나열형 교훈(첫째·둘째·셋째)은 무조건 한 컷(위 4-1). 일반 검증·필터·중복제거를 거치지 않고 맨 앞에 둔다.
    enum_logs: list[dict] = []
    enum_rival: dict[int, int] = {}   # 일반 컷의 자리 → 같은 대목을 쓴 나열 컷의 자리(채점 뒤 판정)
    try:
        if on_progress:
            on_progress(0.70, "첫째·둘째·셋째 나열 교훈을 모으는 중...")
        enum_thread.join()   # 위에서 1차 패스와 동시에 시작해 둔 호출 — 보통 이미 끝나 있다
        if "error" in enum_box:
            raise enum_box["error"]
        enum_cuts, enum_logs = enum_box.get("result") or ([], [])
        if enum_cuts:
            # 일반 컷이 같은 첫째·둘째 구간을 잡았으면 쇼츠 두 개가 겹쳐 나온다 → 나열 컷과 30% 이상 겹치는 일반 컷은 뺀다.
            # 겹침은 **실제로 남기는 문장**으로 잰다(2026-11-17 실측 ZxqNWy2N6FY): 나열 컷은 점프컷이라 원본 구간이
            # S99~S139처럼 넓은데(남기는 건 13문장), 구간 겹침으로 재면 그 안의 전혀 다른 사연 컷(담배 66점·클리블랜드
            # 56점)이 40점짜리 나열 컷 때문에 통째로 버려졌다 — 실행마다 좋은 컷이 있다 없다 하던 원인.
            def _kept(c):
                out = set()
                for a0, b0 in kept_runs(int(c["start"]), int(c["end"]), [tuple(x) for x in (c.get("skip") or [])]):
                    out.update(range(a0, b0 + 1))
                return out
            def _dur(idxs):
                return sum(max(0.0, sentences[k].end - sentences[k].start) for k in idxs)
            def _ov(a, b):
                ka, kb = _kept(a), _kept(b)
                return _dur(ka & kb) / max(1e-6, min(_dur(ka), _dur(kb)))
            # 2026-12-29: 겹치는 일반 컷을 채점 **전에** 버리던 것을 채점 **뒤** 판정으로 바꿨다. 실측 2편×2모델 네 번의
            # 실행 모두에서 일반 컷 1~3개가 29~58점짜리 나열 컷에 밀려 채점도 못 받고 사라졌다 — nOUez83I-qY는 그 설교에서
            # 공감이 가장 큰 대목("안 주시면 안 감사해요? … 그때 김양하고 결혼했으면 어떡할 뻔했어 … 하나님의 계획은
            # 후회함이 없어요", 끊김 없는 50초)이 '첫째: 하나님의 약속을 믿어야 합니다 →(6분 30초 건너뜀)→ 내 뜻대로 되면
            # 망해요'라는 나열 컷에 흡수됐다. 나열 컷은 그대로 두고(무조건 한 편씩), 겹치는 일반 컷은 같이 채점해
            # 나열 컷보다 분명히 높을 때만(ENUM_RIVAL_MARGIN) 함께 남긴다.
            for j, c in enumerate(fixed):
                best_ov, best_k = max((_ov(c, ec), k) for k, ec in enumerate(enum_cuts))
                if best_ov >= 0.3:
                    enum_rival[len(enum_cuts) + j] = best_k   # fixed = enum_cuts + 일반 컷: 자리 번호는 이후 안 바뀐다
            if enum_rival:
                print(f"[v2] 나열 컷과 겹치는 일반 컷 {len(enum_rival)}개 — 채점 뒤 나열 컷보다 높을 때만 남김", flush=True)
            fixed = enum_cuts + fixed
    except QuotaExceededError:
        raise
    except Exception as exc:  # noqa: BLE001 - 나열 컷 실패로 일반 선정을 잃지 않는다
        print(f"[v2] 나열 컷 실패: {exc}", flush=True)
    if debug_path is not None:
        try:
            import json
            from pathlib import Path
            dbg = {
                "sentences": [{"idx": s.idx, "start": s.start, "end": s.end, "text": s.text} for s in sentences],
                "raw_cuts": raw_cuts, "verify": verify_logs, "merge_log": merge_log, "polemic_log": polemic_log,
                "bible_log": bible_log, "biased_log": biased_log, "enum_log": enum_logs, "refine_log": refine_log, "recall_log": recall_log,
                "final_cuts": [{**c, "start_sec": sentences[c["start"]].start, "end_sec": sentences[c["end"]].end,
                                "keep_ranges": cut_keep_ranges(c, sentences),
                                "eff_sec": _eff_dur(sentences, c["start"], c["end"], _skips_of(c))}
                               for c in fixed],
            }
            Path(debug_path).write_text(json.dumps(dbg, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 - 디버그 저장 실패는 선정에 영향 없음
            print(f"[v2] 디버그 저장 실패: {exc}", flush=True)
    if not fixed:
        return []

    # --- 2차: 실제 대사 채점
    def _tz_dur(c: dict) -> float:
        tz = c.get("teaser")
        return (_sentence_cut_end(sentences, int(tz[1])) - sentences[int(tz[0])].start) if tz else 0.0

    items = []
    for i, c in enumerate(fixed):
        # 점프컷으로 들어낸 문장은 채점 대상에서도 뺀다(실제로 들리는 대사만). 이음새는 ' … ', 콜드 오픈은 맨 앞에 표시.
        items.append({
            "index": i, "duration": _eff_dur(sentences, c["start"], c["end"], _skips_of(c)) + _tz_dur(c),
            "appeal": c.get("appeal", ""), "core_line": sentences[c["core"]].text, "text": score_text(c, sentences),
        })
    # --- 앞 사정 붙이기 후보: 원래 컷과 같은 호출에서 나란히 채점해 더 나을 때만 바꾼다(아래).
    echo_variants: list[tuple[int, dict]] = []
    for i, c in enumerate(fixed):
        v = echo_setup_variant(c, sentences, hard_max_duration_sec)
        if v is not None:
            items.append({
                "index": len(items), "duration": _eff_dur(sentences, v["start"], v["end"], _skips_of(v)) + _tz_dur(v),
                "appeal": v.get("appeal", ""), "core_line": sentences[v["core"]].text,
                "text": score_text(v, sentences),
            })
            echo_variants.append((i, v))
    # --- 콜드 오픈 후보(일반 컷): 핵심 한마디를 맨 앞에 미리 트는 판. 같은 호출에서 원래 컷과 나란히 채점한다(점수 축만).
    cold_variants: list[tuple[int, dict]] = []
    cold_base = len(items)
    for i, c in enumerate(fixed):
        v = cold_open_variant(c, sentences, hard_max_duration_sec)
        if v is not None:
            items.append({
                "index": len(items), "variant": True,
                "duration": _eff_dur(sentences, v["start"], v["end"], _skips_of(v)) + _tz_dur(v),
                "appeal": v.get("appeal", ""), "core_line": sentences[v["core"]].text, "text": score_text(v, sentences),
            })
            cold_variants.append((i, v))
    if on_progress:
        on_progress(0.72, "확정된 구간을 채점하는 중...")
    scored: dict[int, dict] = {}
    try:
        raw_scores = _invoke_claude_json(
            build_score_prompt(items, score_extra_block), model=score_model, thinking_tokens=score_thinking_tokens,
            timeout_sec=600, on_progress=_prog(0.72, 0.98), max_clips=len(items),
        )
        for r in raw_scores:
            try:
                scored[int(r.get("index"))] = r
            except (TypeError, ValueError, AttributeError):  # 원소 하나가 dict가 아니어도 나머지는 살린다
                continue
    except Exception as exc:  # noqa: BLE001 - 채점 실패해도 컷은 살린다
        print(f"[v2] 2차 채점 실패(컷은 유지, 기본 점수): {exc}", flush=True)

    # 앞 사정을 붙인 후보가 이해도는 안 떨어지면서 (이해도+훅+결말) 합이 1점 이상 높으면 그 후보로 바꾼다.
    for k, (i, v) in enumerate(echo_variants):
        rv, ro = scored.pop(len(fixed) + k, None), scored.get(i)
        if not rv or not ro:
            continue
        def _tot(r: dict) -> float:
            return sum((_num(r.get(x)) or 0) for x in ("followable", "hook", "payoff"))
        fo, fv = _num(ro.get("followable")) or 0, _num(rv.get("followable")) or 0
        if fv >= fo and _tot(rv) >= _tot(ro) + 1:
            print(f"[v2] 앞 사정 붙이기 클립 {i}: S{fixed[i]['start']} → S{v['start']}~S{v['echo_setup'][1]} + S{fixed[i]['start']}~ "
                  f"(이해도 {fo:.0f}→{fv:.0f}, 합 {_tot(ro):.0f}→{_tot(rv):.0f})", flush=True)
            fixed[i] = v
            scored[i] = {**rv, "index": i}
        else:
            print(f"[v2] 앞 사정 붙이기 클립 {i}: 후보 S{v['start']}~ 채택 안 함 "
                  f"(이해도 {fo:.0f}→{fv:.0f}, 합 {_tot(ro):.0f}→{_tot(rv):.0f})", flush=True)

    # 콜드 오픈 후보: 훅이 분명히 오르고 이해도가 안 떨어지고 총점도 오를 때만 채택(cold_open_wins). 앞 사정 붙이기가
    # 이미 채택된 컷은 건드리지 않는다(그 판은 시작이 달라져 이 후보의 채점이 맞지 않는다).
    for k, (i, v) in enumerate(cold_variants):
        rv, ro = scored.pop(cold_base + k, None), scored.get(i)
        if not rv or not ro or fixed[i].get("echo_setup"):
            continue
        tz_txt = sentences[v["teaser"][0]].text[:28]
        ho, hv = _num(ro.get("hook")) or 0, _num(rv.get("hook")) or 0
        if cold_open_wins(ro, rv):
            print(f"[v2] 콜드 오픈 클립 {i}: '{tz_txt}'를 맨 앞에 (훅 {ho:.0f}→{hv:.0f}, "
                  f"{compute_scores(ro)['score']}→{compute_scores(rv)['score']}점)", flush=True)
            fixed[i] = v
            scored[i] = {**ro, **{x: rv[x] for x in ("core_score", "followable", "confusing", *VIRAL_WEIGHTS) if x in rv},
                         "index": i}
            fixed[i]["why"] = (str(fixed[i].get("why", "")).strip()
                               + f" ▶ 핵심 한마디를 맨 앞에 미리 틉니다(훅 {ho:.0f}→{hv:.0f})").strip()
        else:
            print(f"[v2] 콜드 오픈 클립 {i}: 후보 '{tz_txt}' 채택 안 함 (훅 {ho:.0f}→{hv:.0f})", flush=True)

    # --- 이해도 수선(2026-11-16): 처음 보는 눈(채점)이 "여기서 막힌다"고 한 컷은 그 지점을 정밀 패스에 돌려줘 한 번 고치게
    # 하고, 고친 컷만 다시 채점해 이해도가 오르면 받아들인다. 관문 탈락 컷이 있을 때만 호출 2회가 더 든다.
    bad = [i for i, c in enumerate(fixed) if not c.get("enum")
           and (_num(scored.get(i, {}).get("followable")) or 10) <= FOLLOWABLE_SOFT]
    if bad and refine_pass:
        if on_progress:
            on_progress(0.98, "이해가 막히는 컷을 다시 다듬는 중...")
        try:
            def _sig(c: dict):
                return (int(c["start"]), int(c["end"]), tuple(_skips_of(c)))

            bad_set = set(bad)
            changed: list[tuple[int, dict]] = []
            # 모델에게 다시 고쳐 달라는 호출은 기본으로 끈다(2026-12-29). 실측 4회(nOUez83I-qY Opus 2회·Fable 1회 +
            # 2026-11-16 기록) 모두 모델은 "고칠 게 없다"로 답해 채택된 적이 없는데 호출 하나가 20~25초를 썼다.
            # 실제로 이해도를 올린 건 아래에서 규칙으로 만드는 후보들이다. highlights.repair_with_model: true로 되살린다.
            if repair_with_model:
                subs = [{**fixed[i], "_issue": str(scored[i].get("confusing") or "설정이 빠져 이해가 어렵다")} for i in bad]
                repaired, _ = refine_cuts(
                    subs, sentences, model=model, thinking_tokens=refine_thinking_tokens,
                    min_sec=min_duration_sec, max_sec=max_duration_sec, hard_max_sec=hard_max_duration_sec,
                    max_span_sec=max_span_sec,
                )
                changed = [(i, rc) for i, rc in zip(bad, repaired) if _sig(rc) != _sig(fixed[i])]
            # 모델이 "고칠 게 없다"고 해도(실측 2편 모두 그랬다) 후보를 직접 만든다: 막히는 이유는 거의 언제나
            # '앞 설정이 없다' 아니면 '가운데를 들어냈다'이므로, 앞 2·4문장을 붙인 것과 들어낸 자리를 되살린 것을
            # 길이 상한 안에서 만들어 같은 채점기로 다시 재고, 이해도가 가장 높은 것을 고른다.
            for i in bad:
                c0 = fixed[i]
                seen = {_sig(c0)} | {_sig(rc) for j, rc in changed if j == i}
                variants = []
                for back in (2, 4):
                    ns = max(0, int(c0["start"]) - back)
                    if ns < int(c0["start"]):
                        variants.append({**c0, "start": ns})
                # 막히는 이유에 따옴표로 적힌 이름·대상('송 집사')이 처음 나오는 앞 문장 하나만 붙이고 그 사이는 들어낸다
                # — 사연이 이미 상한에 닿아 있어(실측 83초) 앞 문장을 통째로 붙일 수 없을 때의 가장 싼 설정 보강.
                st0 = int(c0["start"])
                issue = str(scored[i].get("confusing") or "")
                for tok in re.findall(r"['‘\"“]([^'’\"”]{2,12})['’\"”]", issue):
                    key = re.sub(r"^(이|그|저)\s+", "", tok).replace(" ", "")
                    hit = next((j for j in range(max(0, st0 - 15), st0)
                                if key and key in sentences[j].text.replace(" ", "")), None)
                    if hit is not None:
                        sk = _skips_of(c0) + ([(hit + 1, st0 - 1)] if hit + 1 <= st0 - 1 else [])
                        variants.insert(0, {**c0, "start": hit, "skip": sorted(sk)})
                        break
                if _skips_of(c0):
                    variants.append({**c0, "skip": []})
                    variants.append({**c0, "skip": [], "start": max(0, int(c0["start"]) - 2)})
                for v in variants:
                    if _sig(v) in seen:
                        continue
                    if _eff_dur(sentences, int(v["start"]), int(v["end"]), _skips_of(v)) > float(hard_max_duration_sec):
                        continue
                    seen.add(_sig(v))
                    changed.append((i, v))
            if changed:
                items2 = []
                for k, (i, rc) in enumerate(changed):
                    items2.append({
                        "index": k, "duration": _eff_dur(sentences, rc["start"], rc["end"], _skips_of(rc)) + _tz_dur(rc),
                        "appeal": rc.get("appeal", ""), "core_line": sentences[rc["core"]].text,
                        "text": score_text(rc, sentences),
                    })
                raw2 = _invoke_claude_json(
                    build_score_prompt(items2, score_extra_block), model=score_model,
                    thinking_tokens=score_thinking_tokens, timeout_sec=600, max_clips=len(items2),
                )
                for r2 in raw2:
                    try:
                        i, rc = changed[int(r2.get("index"))]
                    except (TypeError, ValueError, AttributeError, IndexError):
                        continue
                    old_f = _num(scored[i].get("followable")) or 0
                    new_f = _num(r2.get("followable")) or 0
                    if new_f > old_f and i in bad_set:
                        print(f"[v2] 이해도 수선 클립 {i}: S{fixed[i]['start']}~S{fixed[i]['end']} → S{rc['start']}~S{rc['end']} "
                              f"(이해도 {old_f:.0f}→{new_f:.0f})", flush=True)
                        fixed[i] = {k2: v for k2, v in rc.items() if k2 != "_issue"}
                        scored[i] = r2
                        if new_f > FOLLOWABLE_SOFT:
                            bad_set.discard(i)  # 충분히 풀렸으면 뒤 후보는 보지 않는다(짧은 후보가 앞에 있다)
                    else:
                        print(f"[v2] 이해도 수선 클립 {i}: 후보 S{rc['start']}~S{rc['end']} 이해도 {old_f:.0f}→{new_f:.0f} — 채택 안 함", flush=True)
            else:
                print(f"[v2] 이해도 수선: 탈락 {len(bad)}개 중 고칠 수 있는 컷 없음", flush=True)
        except QuotaExceededError:
            raise
        except Exception as exc:  # noqa: BLE001 - 수선 실패는 원래 컷(관문 감점)으로 간다
            print(f"[v2] 이해도 수선 실패(원래 컷 유지): {exc}", flush=True)

    clips: list[Clip] = []
    for i, c in enumerate(fixed):
        s, e = sentences[c["start"]], sentences[c["end"]]
        r = scored.get(i, {})
        core_line = sentences[c["core"]].text
        clip_start, hook_text = trim_lead_words(s)  # "그래서 베드로가…" → "베드로가…"부터
        # 2차 채점이 실패/누락된 클립: 예전엔 전 축 6점(=60점)으로 채웠는데, 정직하게 채점된
        # 클립 상당수가 60점 미만이라 **채점 못 한 클립이 2~3위로 올라가는 순위 역전**이 났다
        # (main.py가 score 내림차순으로 정렬). 이제 명시적으로 바닥 점수를 주고 맨 뒤로 보낸다.
        # 행은 있는데 점수 축이 하나도 없으면(예: {"index":0,"title":…}) 채점 실패와 같다 — 예전엔
        # 하위호환 경로가 core·viral을 5로 채워 50점이 돼, 정직하게 낮게 채점된 클립보다 위로 갔다.
        if r and any(_num(r.get(k)) is not None for k in ("core_score", "viral_score", *VIRAL_WEIGHTS)):
            computed = compute_scores(r)
        else:
            computed = compute_scores({"core_score": 1, "hook": 1, "retention": 1, "emotion": 1,
                                       "relatability": 1, "payoff": 1, "quotability": 1})
            print(f"[v2] 클립 {i} 채점 결과 없음 — 최하위로 보냄", flush=True)
        if c.get("polemic") or c.get("bible_story") or c.get("biased"):
            # 후보 부족으로 살려 둔 타자 비판/성경 인물 이야기 컷: 점수 상한을 걸어 항상 맨 아래
            computed["score"] = min(int(computed["score"]), 30)
        # 이해도 관문(2026-11-16 "어떤 링크를 넣어도 같은 품질"): 채점은 실제로 남는 대사만 본다 — 그 눈으로 '처음 보는
        # 사람이 따라올 수 있는가'를 매기게 하고, 못 따라오는 컷은 다른 축이 아무리 높아도 뒤로 보낸다. 실측
        # (nOUez83I-qY 3회 분석): 같은 사연이 실행마다 '설정 없이 시작' / '가운데가 잘려 결말만' 으로 다르게 망가졌고,
        # 그대로 1~3위에 올랐다. 고르는 쪽은 앞뒤 문맥을 알아서 빠진 걸 못 느낀다 — 모르는 눈으로 한 번 거른다.
        follow = _num(r.get("followable")) if r else None
        confusing = str(r.get("confusing", "") or "").strip() if r else ""
        if follow is not None and follow <= FOLLOWABLE_GATE:
            capped = min(int(computed["score"]), FOLLOWABLE_CAP)
            print(f"[v2] 클립 {i} 이해도 {follow:.0f} ≤ {FOLLOWABLE_GATE} → 점수 {computed['score']}→{capped} ({confusing})", flush=True)
            computed["score"] = capped
            c["why"] = (str(c.get("why", "")).strip() + f" ⚠ 처음 보면 이해가 어려움: {confusing}").strip()
        elif follow is not None and follow <= FOLLOWABLE_SOFT:
            soft = int(round(int(computed["score"]) * 0.9))
            print(f"[v2] 클립 {i} 이해도 {follow:.0f}(경계) → 점수 {computed['score']}→{soft} ({confusing})", flush=True)
            computed["score"] = soft
        # 점프컷: 남길 구간(절대초). 첫 구간의 시작은 말버릇 트림을 반영한다. 한 구간뿐이면 빈 목록(=전체 사용).
        keep_abs = cut_keep_ranges(c, sentences)
        if len(keep_abs) > 1:
            keep_abs[0] = [max(keep_abs[0][0], clip_start), keep_abs[0][1]]
        else:
            keep_abs = []

        def _f(k: str):
            try:
                return float(r[k]) if r.get(k) is not None else None
            except (TypeError, ValueError):
                return None

        clips.append(Clip(
            start=clip_start, end=e.end,
            title=str(r.get("title") or c.get("thesis") or core_line).strip()[:40],
            caption=str(r.get("caption", "")).strip(),
            hashtags=_as_str_list(r.get("hashtags")) or ["#설교", "#은혜", "#말씀"],
            reason=str(c.get("why", "")).strip(),
            score=computed["score"], core_score=computed["core_score"], viral_score=computed["viral_score"],
            hook_score=_f("hook"), retention_score=_f("retention"), emotion_score=_f("emotion"),
            relatability_score=_f("relatability"), payoff_score=_f("payoff"), quotability_score=_f("quotability"),
            appeal=str(c.get("appeal", "")).strip(),
            hook_line=hook_text, payoff_line=e.text, core_line=core_line,
            insight=str(r.get("insight", "")).strip(),
            anchored=True,  # 경계가 문장 시각으로 확정됨 — 렌더의 끝 스냅은 미세조정만
            title_candidates=_as_str_list(r.get("title_candidates"), split=False),
            keywords=_as_str_list(r.get("keywords")),
            keep_ranges=keep_abs,
            enum_items=int(c.get("enum_items") or 0), enum_index=int(c.get("enum_index") or 0),
            teaser_range=([round(sentences[c["teaser"][0]].start, 3), round(_sentence_cut_end(sentences, c["teaser"][1]), 3)]
                          if c.get("teaser") else []),
        ))
    # 나열 컷과 같은 대목을 쓴 일반 컷: 나열 컷보다 분명히 높게 채점됐을 때만 남긴다(위 ENUM_RIVAL_MARGIN).
    drop = enum_rival_drops([int(cl.score) for cl in clips], enum_rival)
    for i, k in sorted(enum_rival.items()):
        if not (0 <= i < len(clips) and 0 <= k < len(clips)):
            continue
        c, mine, theirs = fixed[i], int(clips[i].score), int(clips[k].score)
        if i in drop:
            print(f"[v2] 클립 {i} S{c['start']}~S{c['end']}: 나열 {fixed[k].get('enum_index')}편과 겹침"
                  f"({mine}점 < {theirs}점+{ENUM_RIVAL_MARGIN}) — 제외", flush=True)
            continue
        print(f"[v2] 클립 {i} S{c['start']}~S{c['end']}: 나열 {fixed[k].get('enum_index')}편과 같은 대목이지만 "
              f"{mine}점 > {theirs}점 — 함께 남김", flush=True)
        # 두 편이 같은 대사를 쓰므로 둘 다 올리면 중복이다 — 후보 목록에서 바로 보이게 사유에 적어 둔다.
        clips[i].reason = (f"{clips[i].reason} ※ 나열 {fixed[k].get('enum_index')}편과 같은 대목 — "
                           f"둘 중 하나만 올리세요(이쪽이 {mine - theirs}점 높음)").strip()
    return [cl for i, cl in enumerate(clips) if i not in drop]
