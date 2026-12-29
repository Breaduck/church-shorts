"""컷 경계를 실제 소리의 '조용한 틈'에 맞춘다(단어 시각 스냅 다음 단계).

왜(2026-12-29 "끊는 타이밍이 좀 어색한데"): 경계는 정밀 전사(whisper)의 단어 시각으로 맞추는데(captions.snap_ranges_to_words),
그 시각 자체가 실제 소리와 0.05~0.2초 어긋난다. 말이 이어지는 자리의 점프컷에서 그만큼이면 음절 반 토막이 붙거나
잘린다. 사람 편집자는 파형을 보고 말과 말 사이의 틈에서 자른다 — 그 단계다.

보수적으로만 움직인다:
  - 경계에서 아주 가까운 곳(시작은 앞으로 0.12초·뒤로 0.05초, 끝은 앞으로 0.05초·뒤로 0.12초)만 본다.
  - 그 창 안에 뚜렷한 틈(가장 조용한 곳보다 4dB 이내가 60ms 이상 이어지는 곳)이 있고, 지금 자리는 말소리 위일 때만 옮긴다.
    이미 조용한 자리면 그대로(다시 구워도 값이 흘러가지 않는다). 창 전체가 비슷한 크기(10dB 미만 차이)면 손대지 않는다.
  - 사용자가 직접 자른 클립(trimmed)은 호출부가 건너뛴다.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

HOP_SEC = 0.005
WIN_SEC = 0.02
START_BACK, START_FWD = 0.12, 0.05
END_BACK, END_FWD = 0.05, 0.12
QUIET_MARGIN_DB = 4.0      # 창 안 최저보다 이만큼 이내면 '조용함'
MIN_QUIET_RUN_SEC = 0.06   # 이보다 짧은 조용함은 낱말 속 파열음(ㅂ·ㄷ·ㄱ) 막힘이라 틈으로 보지 않는다
MIN_RANGE_DB = 10.0        # 창 안 최대-최저가 이보다 작으면 틈이 없는 것(계속 말하는 중이거나 계속 조용함)
EDGE_LEAD_SEC = 0.03       # 틈 가장자리에서 이만큼 안쪽에 선다(말머리 앞 숨·말끝 잔향을 조금 남긴다)
MIN_PIECE_SEC = 0.5
REAL_GAP_SEC = 0.3         # 조각 사이가 이보다 좁으면(자르기만 하고 안 지운 분할) 그 안쪽 가장자리는 그대로


def audio_level_db(video_path: Path, t0: float, t1: float, sr: int = 16000) -> np.ndarray:
    """[t0, t1] 구간 소리 크기(dB) 배열. i번째 값은 t0 + i*HOP_SEC + WIN_SEC/2 근처의 크기. 실패하면 빈 배열."""
    t0 = max(0.0, float(t0))
    if t1 - t0 < WIN_SEC * 2:
        return np.zeros(0, dtype=np.float32)
    try:
        raw = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t0:.3f}", "-to", f"{t1:.3f}", "-i", str(video_path),
             "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
            capture_output=True, timeout=300,
        ).stdout
    except Exception:  # noqa: BLE001 - 소리를 못 읽으면 경계는 그대로 둔다
        return np.zeros(0, dtype=np.float32)
    x = np.frombuffer(raw[: len(raw) // 2 * 2], dtype=np.int16).astype(np.float64) / 32768.0
    hop, win = int(sr * HOP_SEC), int(sr * WIN_SEC)
    if len(x) < win + hop:
        return np.zeros(0, dtype=np.float32)
    sq = np.concatenate([[0.0], np.cumsum(x * x)])
    idx = np.arange(0, len(x) - win + 1, hop)
    rms = np.sqrt(np.maximum(0.0, sq[idx + win] - sq[idx]) / win)
    return (20.0 * np.log10(np.maximum(rms, 1e-5))).astype(np.float32)


def _idx(t_rel: float) -> int:
    return int(round((t_rel - WIN_SEC / 2) / HOP_SEC))


def _time(i: int) -> float:
    return i * HOP_SEC + WIN_SEC / 2


def quiet_point(level: np.ndarray, t_rel: float, back: float, fwd: float, is_start: bool) -> float:
    """t_rel(레벨 배열 기준 상대초) 근처의 틈으로 옮긴 시각. 옮길 이유가 없으면 t_rel 그대로."""
    n = len(level)
    if n == 0:
        return t_rel
    i0, i1 = max(0, _idx(t_rel - back)), min(n - 1, _idx(t_rel + fwd))
    ic = min(n - 1, max(0, _idx(t_rel)))
    if i1 - i0 < 4:
        return t_rel
    seg = level[i0: i1 + 1]
    mn, mx = float(seg.min()), float(seg.max())
    if mx - mn < MIN_RANGE_DB:
        return t_rel
    thr = mn + QUIET_MARGIN_DB
    if float(level[ic]) <= thr:
        return t_rel                      # 이미 틈에 서 있다
    need = max(1, int(round(MIN_QUIET_RUN_SEC / HOP_SEC)))
    runs: list[tuple[int, int]] = []
    k = i0
    while k <= i1:
        if level[k] <= thr:
            j = k
            while j + 1 <= i1 and level[j + 1] <= thr:
                j += 1
            # 창 가장자리에 걸친 조용함은 창 밖으로 더 이어질 수 있으니 길이 조건을 묻지 않는다
            if j - k + 1 >= need or k == i0 or j == i1:
                runs.append((k, j))
            k = j + 1
        else:
            k += 1
    if not runs:
        return t_rel
    lead = int(round(EDGE_LEAD_SEC / HOP_SEC))

    def _target(run: tuple[int, int]) -> int:
        a, b = run
        # 시작 경계는 틈의 끝(말머리 직전) 쪽, 끝 경계는 틈의 처음(말끝 직후) 쪽에 선다
        return max(a, b - lead) if is_start else min(b, a + lead)

    best = min((_target(r) for r in runs), key=lambda i: abs(i - ic))
    return _time(best)


def snap_ranges_to_quiet(video_path: Path, ranges: list, pad: float = 0.4) -> list[list[float]]:
    """구간(절대초) 목록의 가장자리를 소리의 틈에 맞춘 새 목록. 조각마다 가장자리 주변만 디코드한다."""
    out = [[float(a), float(b)] for a, b in (ranges or []) if float(b) > float(a)]
    orig = [list(r) for r in out]
    n = len(out)
    for k in range(n):
        a, b = out[k]
        if k == 0 or orig[k][0] - orig[k - 1][1] >= REAL_GAP_SEC:
            t0 = max(0.0, a - pad)
            lv = audio_level_db(video_path, t0, a + pad)
            na = t0 + quiet_point(lv, a - t0, START_BACK, START_FWD, True)
            if k > 0:
                na = max(na, out[k - 1][1])
            if b - na >= MIN_PIECE_SEC:
                a = na
        if k == n - 1 or orig[k + 1][0] - orig[k][1] >= REAL_GAP_SEC:
            t0 = max(0.0, b - pad)
            lv = audio_level_db(video_path, t0, b + pad)
            nb = t0 + quiet_point(lv, b - t0, END_BACK, END_FWD, False)
            if k + 1 < n:
                nb = min(nb, orig[k + 1][0])
            if nb - a >= MIN_PIECE_SEC:
                b = nb
        out[k] = [round(a, 3), round(b, 3)]
    return out


def snap_clip_to_quiet(video_path: Path, clip) -> tuple[float, float, list[list[float]]]:
    """클립의 (start, end, keep_ranges)를 소리의 틈에 맞춘 값으로 돌려준다(captions.snap_clip_ranges와 같은 모양)."""
    kr = [[float(a), float(b)] for a, b in (getattr(clip, "keep_ranges", None) or [])]
    ranges = kr if len(kr) >= 2 else [[float(clip.start), float(clip.end)]]
    snapped = snap_ranges_to_quiet(video_path, ranges)
    if not snapped:
        return float(clip.start), float(clip.end), kr if len(kr) >= 2 else []
    return snapped[0][0], snapped[-1][1], (snapped if len(snapped) > 1 else [])
