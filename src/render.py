"""ffmpeg로 클립 컷 -> 9:16 변환(+Ken Burns) -> 무음 제거 -> 자막 번인까지 한 번에 처리"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import subprocess
import threading
import time
import traceback
from pathlib import Path

from src.captions import build_ass_for_clip, shift_ass_times
from src.highlights import Clip, merge_ranges
from src.transcribe import Segment


def _probe_fps(video_path: Path) -> float:
    """소스 영상의 실제 프레임레이트를 가져온다. zoompan에 하드코딩된 fps를 쓰면
    (예: 25) 실제 소스가 60fps일 때 영상 길이가 fps 비율만큼(60/25=2.4배) 늘어나버리는
    버그가 생기므로, 반드시 소스에 맞는 fps를 zoompan에 넘겨야 한다."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=r_frame_rate", "-of", "default=noprint_wrappers=1:nokey=1",
         str(video_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    raw = proc.stdout.strip()
    try:
        if "/" in raw:
            num, den = raw.split("/")
            return float(num) / float(den)
        return float(raw)
    except (ValueError, ZeroDivisionError):
        return 30.0  # 안전한 기본값


def _probe_resolution(video_path: Path) -> tuple[int, int]:
    """소스 영상의 실제 가로x세로 픽셀 크기를 가져온다 (원본 비율을 유지한 채 둥근 박스를
    만들려면 이 비율을 알아야 크롭/확대 없이 정확히 맞출 수 있다)."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(video_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    try:
        w_str, h_str = proc.stdout.strip().split("x")
        return int(w_str), int(h_str)
    except (ValueError, AttributeError):
        return 1920, 1080  # 안전한 기본값 (16:9)


def _probe_display_resolution(video_path: Path) -> tuple[int, int]:
    """실제로 화면에 보이는 가로x세로를 반환한다(회전 메타데이터 반영).

    스마트폰 세로 촬영 영상은 흔히 센서 그대로(가로 픽셀, 예: 1280x720)로 저장하고
    90/270도 회전 태그로 재생기가 세로로 돌려 보여준다(특히 iOS). ffmpeg CLI는 기본
    -autorotate가 켜져 있어 디코딩 단계에서 프레임을 실제로 돌리는데, 우리 필터 체인의
    목표 해상도를 '회전 반영 전' width/height로 계산하면 이미 세로로 돌아간 프레임을
    가로 캔버스에 욱여넣어 영상이 찌그러진다. 회전이 90/270이면 width/height를 바꿔 반환."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json",
         str(video_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    w, h, rot = 1920, 1080, 0
    try:
        stream = (json.loads(proc.stdout).get("streams") or [{}])[0]
        w, h = int(stream["width"]), int(stream["height"])
        tag = (stream.get("tags") or {}).get("rotate")
        if tag is not None:
            rot = int(tag) % 360
        else:
            for sd in stream.get("side_data_list") or []:
                if "rotation" in sd:
                    rot = int(round(float(sd["rotation"]))) % 360
                    break
    except (ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError):
        pass
    if rot in (90, 270):
        w, h = h, w
    return w, h


def _detect_silences(
    video_path: Path,
    start: float,
    end: float,
    threshold_db: float,
    min_duration_sec: float,
) -> list[tuple[float, float]]:
    """clip 구간(start~end, 원본 기준) 안에서 무음 구간을 찾아 (클립 내부 상대시작, 상대끝) 리스트로 반환."""
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner",
        "-ss", str(start), "-to", str(end), "-i", str(video_path),
        "-af", f"silencedetect=noise={threshold_db}dB:d={min_duration_sec}",
        "-f", "null", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    stderr = proc.stderr

    silences: list[tuple[float, float]] = []
    silence_start = None
    for line in stderr.splitlines():
        if "silence_start" in line:
            try:
                silence_start = float(line.split("silence_start:")[1].strip().split()[0])
            except (IndexError, ValueError):
                silence_start = None
        elif "silence_end" in line and silence_start is not None:
            try:
                part = line.split("silence_end:")[1].strip().split("|")[0].strip()
                silences.append((silence_start, float(part)))
            except (IndexError, ValueError):
                pass
            silence_start = None
    return silences


def _build_keep_segments(
    clip_duration: float, silences: list[tuple[float, float]], min_gap_sec: float = 0.15
) -> list[tuple[float, float]]:
    """무음 구간을 제외한, 실제로 남길 구간들(클립 내부 상대시간)을 계산.
    무음을 완전히 0으로 자르지 않고 min_gap_sec만큼만 남겨 자연스러운 호흡을 유지."""
    keep: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in silences:
        keep_until = s + min_gap_sec / 2 if e - s > min_gap_sec else e
        if keep_until > cursor:
            keep.append((cursor, keep_until))
        cursor = max(cursor, e - min_gap_sec / 2)
    if cursor < clip_duration:
        keep.append((cursor, clip_duration))
    return keep if keep else [(0.0, clip_duration)]


def _intersect_intervals(
    a: list[tuple[float, float]], b: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """두 '남길 구간' 목록의 교집합(둘 다 남기라고 한 구간만 남긴다). 짧은 파편은 버린다."""
    out: list[tuple[float, float]] = []
    for s1, e1 in a:
        for s2, e2 in b:
            s, e = max(s1, s2), min(e1, e2)
            if e - s > 0.05:
                out.append((s, e))
    out.sort()
    return out


def _combine_keep(
    duration: float,
    clip_start: float,
    user_keep_abs: list | None,
    silence_keep_rel: list[tuple[float, float]] | None,
    fps: float | None = None,
) -> list[tuple[float, float]] | None:
    """사용자 분할·삭제(keep_ranges, 절대초)와 무음 제거(상대초)를 합쳐 최종 '남길 구간'(상대초)을 만든다.
    전체(0~duration) 한 조각이면 None을 반환해 select 필터 없는 빠른 경로를 탄다.

    fps가 주어지면 모든 경계를 **프레임 격자**(1/fps의 배수)에 맞춘다(2026-12-29). 예전엔 0.01초 격자였는데
    영상(select)은 프레임 단위(30fps면 33ms), 소리(aselect)는 오디오 프레임 단위(1024샘플≈21ms)로 따로 잘려
    이음새마다 영상·소리 길이가 최대 한 프레임씩 어긋났고, 쉼 조이기까지 켜지면 한 클립에 이음새가 5~10곳이라
    뒤로 갈수록 입 모양과 소리가 벌어졌다. 조각 길이가 프레임의 정수 배면 영상은 정확히 그 프레임 수,
    소리는 같은 길이(atrim, 샘플 단위)라 누적 오차가 0이다."""
    if user_keep_abs:
        user_rel = [
            (max(0.0, float(s) - clip_start), min(duration, float(e) - clip_start))
            for s, e in user_keep_abs
        ]
        user_rel = [(s, e) for s, e in merge_ranges((s, e) for s, e in user_rel if e - s > 0.05)]
        if not user_rel:
            user_rel = [(0.0, duration)]
    else:
        user_rel = [(0.0, duration)]

    combined = user_rel if silence_keep_rel is None else _intersect_intervals(user_rel, silence_keep_rel)
    if not combined:
        return None
    if len(combined) == 1 and combined[0][0] <= 0.01 and combined[0][1] >= duration - 0.01:
        return None  # 통째로 남김 = 자를 것 없음(빠른 경로)
    # select 식은 소수 2자리로 찍히는데 자막 리매핑·afade·효과음은 이 값을 원래 정밀도로 써서 컷마다
    # 최대 5ms씩 어긋남이 쌓였다 → 여기서 한 번 반올림해 모두가 같은 값을 쓰게 한다.
    if fps and fps > 1:
        last = int(duration * fps + 1e-6)   # 마지막 온전한 프레임 경계(이 너머엔 영상 프레임이 없다)
        out: list[tuple[float, float]] = []
        for s, e in combined:
            a, b = min(last, int(round(s * fps))), min(last, int(round(e * fps)))
            if b - a < 2:                   # 두 프레임도 안 되는 파편은 화면만 튄다
                continue
            if out and a <= out[-1][1]:     # 격자에 맞추다 붙은 조각은 합친다
                out[-1] = (out[-1][0], max(out[-1][1], b))
            else:
                out.append((a, b))
        if not out or (len(out) == 1 and out[0][0] == 0 and out[0][1] >= last):
            return None
        return [(round(a / fps, 5), round(b / fps, 5)) for a, b in out]
    return [(round(s, 2), round(e, 2)) for s, e in combined]


# 이음새(점프컷·쉼 조이기)에서 소리를 그대로 맞붙이면 파형이 불연속이라 '틱' 소리가 나고 숨·잔향이 뚝 끊긴다.
# 조각마다 이 길이만큼 아주 짧게 줄였다 키워 이음새를 닫는다(사람 귀엔 컷으로만 들린다). 길이는 그대로라 싱크 불변.
SEAM_FADE_SEC = 0.012
CLIP_FADE_IN_SEC = 0.015       # 클립 첫머리도 잡음 한가운데서 시작하므로 같은 이유로 아주 짧게 연다
END_FADE_MIN_SEC = 0.12        # 말끝 바로 뒤에 여유가 없을 때의 최소 끝 페이드(틱 방지용)


def _video_select_expr(keep_segments: list[tuple[float, float]]) -> str:
    """영상 select 식. 반열린 구간 [s, e) — between(양끝 포함)은 격자에 맞춘 조각마다 한 프레임씩 더 뽑는다."""
    return "+".join(f"gte(t,{s:.5f})*lt(t,{e:.5f})" for s, e in keep_segments)


def _audio_keep_filter(keep_segments: list[tuple[float, float]], seam_fade: float = SEAM_FADE_SEC) -> str:
    """남길 구간만 샘플 단위로 잘라(atrim) 이어 붙이는 오디오 필터그래프(입력 1·출력 1이라 -af에 그대로 쓴다).
    이음새에 닿는 쪽 가장자리만 seam_fade초 페이드 — 클립 맨 앞·맨 끝은 건드리지 않는다(끝 페이드는 따로 건다)."""
    n = len(keep_segments)

    def _chain(k: int, s: float, e: float) -> str:
        ln = e - s
        f = min(seam_fade, ln / 4)
        parts = [f"atrim=start={s:.5f}:end={e:.5f}", "asetpts=PTS-STARTPTS"]
        if f > 0.001 and k > 0:
            parts.append(f"afade=t=in:st=0:d={f:.4f}")
        if f > 0.001 and k < n - 1:
            parts.append(f"afade=t=out:st={max(0.0, ln - f):.5f}:d={f:.4f}")
        return ",".join(parts)

    if n == 1:
        return _chain(0, *keep_segments[0])
    heads = "".join(f"[ks{k}]" for k in range(n))
    body = ";".join(f"[ks{k}]{_chain(k, s, e)}[kt{k}]" for k, (s, e) in enumerate(keep_segments))
    tails = "".join(f"[kt{k}]" for k in range(n))
    return f"asplit={n}{heads};{body};{tails}concat=n={n}:v=0:a=1"


def speech_tail_sec(segments: list, clip_start: float, clip_end: float) -> float | None:
    """클립의 마지막 말이 끝난 뒤 클립 끝까지 남은 길이(초). 단어 시각이 없으면 None.
    단어 끝은 다음 단어 시작을 넘지 않게 본다(자동자막의 늘어진 끝 시각 방지)."""
    words = sorted(
        (w for s in (segments or []) for w in (getattr(s, "words", None) or [])
         if (getattr(w, "text", "") or "").strip() and clip_start - 0.5 <= w.start < clip_end + 3.0),
        key=lambda w: w.start,
    )
    last = None
    for i, w in enumerate(words):
        if w.start >= clip_end - 0.05:
            break
        end = float(w.end)
        if i + 1 < len(words):
            end = min(end, float(words[i + 1].start))
        last = min(end, clip_end)
    if last is None:
        return None
    return max(0.0, clip_end - last)


def end_fade_sec(fade_cfg: float, tail: float | None) -> float:
    """끝 소리 페이드 길이. 예전엔 무조건 마지막 0.6초에 걸었는데, 클립 끝이 '마지막 단어 끝 + 0.25초 이내'라
    페이드의 대부분이 **결론 문장의 마지막 어절 위**에 얹혀 말끝이 사그라들었다("…몰라." "…정당화시켜요."가
    먹힘 — 끊는 타이밍이 어색하다는 신고의 끝 쪽 원인). 이제 말이 끝난 뒤 남은 여유(tail)에만 건다:
    여유가 있으면 그만큼(설정값 이내), 여유가 없으면 틱만 막는 0.12초."""
    if fade_cfg <= 0:
        return 0.0
    if tail is None:
        return min(fade_cfg, 0.25)
    return max(min(END_FADE_MIN_SEC, fade_cfg), min(fade_cfg, tail))


def _vertical_transform(background_mode: str, resolution: tuple[int, int], pad_color: str = "white") -> str:
    w, h = resolution
    if background_mode == "crop":
        return f"scale={w}:-2,crop={w}:{h}"
    if background_mode == "pad":
        # 단색 여백 + 중앙 원본 (설교자 화면이 안 잘리고, 원본 자체 자막이 블러로 비치지 않아 산만하지 않음)
        return (
            f"scale={w}:-2:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color={pad_color}"
        )
    # blur 배경 + 중앙 원본 (설교자 화면이 안 잘리도록)
    return (
        f"split=2[bg][fg];"
        f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},gblur=sigma=20[bgblur];"
        f"[fg]scale={w}:-2:force_original_aspect_ratio=decrease[fgscaled];"
        f"[bgblur][fgscaled]overlay=(W-w)/2:(H-h)/2"
    )


def _rounded_mask_expr(w: int, h: int, r: int) -> str:
    """geq 필터용 마스크 표현식: 네 모서리 RxR 영역에서 라운딩 원 밖이면 검정(0), 나머지는 흰색(255)."""
    corners = [
        f"lte(X,{r})*lte(Y,{r})*gt(pow({r}-X,2)+pow({r}-Y,2),pow({r},2))",
        f"lte({w}-X,{r})*lte(Y,{r})*gt(pow({r}-({w}-X),2)+pow({r}-Y,2),pow({r},2))",
        f"lte(X,{r})*lte({h}-Y,{r})*gt(pow({r}-X,2)+pow({r}-({h}-Y),2),pow({r},2))",
        f"lte({w}-X,{r})*lte({h}-Y,{r})*gt(pow({r}-({w}-X),2)+pow({r}-({h}-Y),2),pow({r},2))",
    ]
    expr = "255"
    for c in reversed(corners):
        expr = f"if({c},0,{expr})"
    return expr


_MASK_CACHE_DIR = Path("assets/cache")


def _cache_tmp(final: Path) -> Path:
    """공유 캐시(assets/cache) 파일을 만들 임시 경로. ffmpeg가 최종 이름에 직접 쓰면 도중에 죽었을 때
    잘린 파일이 exists()로 통과해 계속 재사용됐다(마스크면 카드 렌더 전부 실패, 아웃트로면 조용히 누락).
    두 영상이 동시에 렌더하면 같은 캐시를 함께 만들 수 있어 pid·스레드를 넣는다. 확장자는 유지(ffmpeg 포맷 추론)."""
    return final.with_name(f"{final.stem}.{os.getpid()}.{threading.get_ident()}.tmp{final.suffix}")


def _replace_cache(tmp: Path, final: Path) -> None:
    try:
        os.replace(tmp, final)
    except PermissionError:
        # Windows: 다른 렌더가 같은 캐시를 읽는 중이면 교체가 막힌다 — 그쪽 완성본을 쓰면 되므로 버린다.
        tmp.unlink(missing_ok=True)
        if not final.exists():
            raise


def _get_or_create_rounded_mask(vbw: int, vbh: int, r: int) -> Path:
    """둥근 모서리 마스크 이미지를 캐시해서 재사용한다.

    geq는 픽셀마다 수식을 계산해야 해서 영상 전체 프레임에 매번 적용하면 극도로 느리다
    (30초 클립 하나에 몇 분씩 걸릴 정도). 그래서 이 마스크를 '정지 이미지 한 장'에만 한 번
    geq로 구워두고, 실제 영상에는 훨씬 가벼운 alphamerge로 그 마스크를 입힌다.
    """
    _MASK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    mask_path = _MASK_CACHE_DIR / f"rounded_mask_{vbw}x{vbh}_r{r}.png"
    if mask_path.exists():
        return mask_path

    mask_expr = _rounded_mask_expr(vbw, vbh, r)
    tmp_path = _cache_tmp(mask_path)
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=white:s={vbw}x{vbh}",
        "-frames:v", "1",
        "-vf", f"geq=lum='{mask_expr}'",
        # -pix_fmt gray 없으면 PNG가 RGB로 저장되며 YUV<->RGB 변환 과정에서 흰색(255)이
        # 178로 떨어진다. 그러면 alphamerge 시 영상이 70%만 불투명해져 흰 배경이 비쳐
        # 화면 전체가 뿌옇게 보인다("불투명 박스 올린 것 같은" 현상). gray로 저장해야 255 유지.
        "-pix_fmt", "gray",
        str(tmp_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"둥근 모서리 마스크 생성 실패:\n{proc.stderr[-2000:]}")
    _replace_cache(tmp_path, mask_path)
    return mask_path


def _probe_audio_params(video_path: Path) -> tuple[int, int]:
    """(sample_rate, channels)를 가져온다. 아웃트로 concat(-c copy)은 오디오 샘플레이트가
    본 클립과 정확히 같아야 한다 — 다르면 아웃트로 오디오 프레임이 본 클립 타임베이스로
    잘못 해석되어 오디오 트랙만 몇 초씩 길어지고, 플레이어가 남은 오디오 동안 마지막
    프레임(로고)을 정지 표시해 '로고가 3초가 아니라 10초씩 뜨는' 실측 사고가 났다
    (본 클립 44100Hz vs 아웃트로 48000Hz, 2026-09-03)."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate,channels",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    try:
        sr, ch = proc.stdout.split()
        return int(sr), int(ch)
    except (ValueError, IndexError):
        return 44100, 2  # 유튜브 오디오의 흔한 기본값


def _get_or_create_outro_segment(
    image_path: Path, duration_sec: float, resolution: tuple[int, int], fps: float, encoder: str,
    sample_rate: int, channels: int, sound_path: Path | None = None, sound_volume: float = 1.0,
) -> Path:
    """정지 이미지 + 무음(또는 로고 징글)으로 된 아웃트로 영상을 캐시해서 재사용한다.
    sound_path: 로고와 함께 나올 짧은 사운드 로고(scripts/make_outro_jingle.py, 2026-09-27 사용자 요청).

    본 클립과 concat demuxer(-c copy, 재인코딩 없음)로 이어 붙이려면 코덱/해상도/fps/오디오
    샘플레이트·채널까지 정확히 같아야 한다. fps·샘플레이트는 소스 영상마다 달라서 전역
    상수로 캐시할 수 없다 — 파라미터 조합별로 별도 캐시 파일을 둔다."""
    _MASK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    w, h = resolution
    codec = "libx264" if encoder != "h264_qsv" else "h264_qsv"
    fps_key = f"{fps:.3f}".replace(".", "_")
    seg_path = _MASK_CACHE_DIR / (
        # 길이(duration_sec)도 키에 넣는다 — 예전엔 빠져 있어서 로고를 3초→2초로 줄여도(09-03) 옛 3초
        # 캐시가 계속 재사용돼 쇼츠 끝 로고가 3초로 나갔다(2026-09-27 발견).
        f"outro_{image_path.stem}_{w}x{h}_{fps_key}fps_{sample_rate}hz{channels}ch_{codec}"
        f"_{int(round(duration_sec * 1000))}ms"
        + (f"_{sound_path.stem}_v{int(round(sound_volume * 100))}" if sound_path else "") + ".mp4"
    )
    newest_src = max(image_path.stat().st_mtime, sound_path.stat().st_mtime if sound_path else 0)
    if seg_path.exists() and seg_path.stat().st_mtime >= newest_src:
        return seg_path

    tmp_path = _cache_tmp(seg_path)
    video_args = (
        ["-c:v", "h264_qsv", "-global_quality", "23", "-preset", "veryfast"]
        if codec == "h264_qsv"
        else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
    )
    ch_layout = "mono" if channels == 1 else "stereo"
    # 징글이 있으면 그 소리를 본편과 같은 샘플레이트·채널로 맞추고 끝을 무음으로 채운다(concat -c copy 조건).
    audio_in = (
        ["-i", str(sound_path)] if sound_path
        else ["-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl={ch_layout}"]
    )
    audio_filter = (
        ["-af", f"aresample={sample_rate},aformat=channel_layouts={ch_layout},volume={sound_volume},apad"]
        if sound_path else []
    )
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-loop", "1", "-i", str(image_path),
        *audio_in,
        "-t", str(duration_sec),
        # 이미지 비율을 유지한 채 해상도에 맞추고 남는 부분은 흰 패딩(레터박스).
        # 예전 scale={w}:{h} 강제 스케일은 세로 로고(1080x1920)를 16:9 업로드 찬양에
        # 붙일 때 찌그러뜨렸다(그래서 찬양 아웃트로를 끄는 임시조치가 있었음 — 이제
        # 비율이 달라도 안전하므로 켤 수 있다). 로고 배경이 흰색이라 패딩도 흰색.
        "-vf", (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=white,fps={fps}"
        ),
        "-pix_fmt", "yuv420p",
        *video_args,
        *audio_filter,
        "-c:a", "aac", "-b:a", "192k", "-ar", str(sample_rate), "-ac", str(channels),
        "-shortest",
        str(tmp_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 and codec == "h264_qsv":
        fallback = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
        cmd = cmd[: cmd.index("-c:v")] + fallback + cmd[cmd.index("-c:a") :]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"아웃트로 세그먼트 생성 실패:\n{proc.stderr[-2000:]}")
    _replace_cache(tmp_path, seg_path)
    return seg_path


def _append_outro(output_path: Path, outro_path: Path) -> None:
    """concat demuxer로 본 클립 끝에 아웃트로를 이어 붙인다(-c copy: 재인코딩 없이 빠름).

    실패해도 본 렌더는 이미 output_path에 완성돼 있으므로, 아웃트로만 못 붙이고
    원본 클립 그대로 두는 쪽이 렌더 전체를 실패시키는 것보다 안전하다(호출자가 로그만 남김)."""
    list_path = output_path.with_suffix(".concat.txt")
    tmp_path = output_path.with_suffix(".withoutro.mp4")
    def _q(p: Path) -> str:  # concat 목록 인용: 경로 속 ' 는 '\'' 로(예: 사용자 폴더 O'Brien)
        return "'" + p.resolve().as_posix().replace("'", "'\\''") + "'"

    list_path.write_text(f"file {_q(output_path)}\nfile {_q(outro_path)}\n", encoding="utf-8")
    try:
        cmd = [
            "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-c", "copy", str(tmp_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not tmp_path.exists():
            raise RuntimeError(f"아웃트로 이어붙이기 실패:\n{proc.stderr[-2000:]}")
        tmp_path.replace(output_path)
    finally:
        list_path.unlink(missing_ok=True)
        tmp_path.unlink(missing_ok=True)  # replace 성공 시 이미 없음; 실패 시 잔여물 정리


def snap_teaser_range(ts: float, te: float, segments: list) -> tuple[float, float]:
    """티저 구간을 실제 단어 시각(정밀 전사)에 맞춘다. 선정은 유튜브 자동자막 문장 경계로 티저를 잡아서
    0.3~0.5초씩 어긋났다 — 실측 2026-10-26: [449.44, 452.04]인데 실제 "죄를 어떻게 사함받아요?"는
    449.09~451.14 → 첫 단어 '죄를'이 잘리고 다음 문장 '몸이'가 섞였다.
    시작: 구간에 걸친 첫 단어의 시작까지 당긴다. 끝: 원래 끝 근처(+1초 이내)의 마지막 문장부호 단어 끝."""
    words = sorted(
        (w for s in (segments or []) for w in (getattr(s, "words", None) or [])
         # 롤링 자동자막의 몇 초짜리 가짜 단어 제외. 1.6이었을 때 쉼을 삼킨 정밀 단어('사람을' 1.72초)까지 빠져
         # 티저가 그 단어 중간에서 시작했다(2026-10-27 "주시고 코에"로 시작하는 티저 신고) → 2.5.
         if w.end > ts - 2.0 and w.start < te + 2.0 and w.end - w.start <= 2.5),
        key=lambda w: w.start,
    )
    inside = [w for w in words if w.end > ts + 0.05 and w.start < te - 0.05]
    if not inside:
        return ts, te
    first = inside[0]
    prev = [w for w in words if w.end <= first.start + 0.01]
    ns = min(ts, first.start - 0.05)
    if prev:
        ns = max(ns, prev[-1].end)
    ends = [w for w in words if w.start >= first.start and w.end <= te + 1.0
            and (w.text or "").strip()[-1:] in ".?!" and w.end - ns >= 1.0]
    if ends:
        last = ends[-1]
        nxt = [w for w in words if w.start >= last.end - 0.01 and w is not last]
        ne = last.end + 0.15
        if nxt:
            ne = min(ne, nxt[0].start)
    else:
        ne = te
    return (round(ns, 3), round(ne, 3)) if 0.5 <= ne - ns <= 15.0 else (ts, te)


def _prepend_teaser(
    video_path: Path, segments: list, clip: Clip, output_path: Path,
    render_cfg: dict, captions_cfg: dict, encoder: str,
) -> float:
    """clip.teaser_range(절대초)가 있으면 그 구간을 같은 설정으로 따로 렌더해 output_path 앞에 이어 붙인다.
    반환: 붙인 티저 길이(초, 없으면 0). 같은 파이프라인·같은 인코더로 만들어 concat -c copy 조건(코덱·해상도·
    오디오 파라미터 일치)을 맞춘다. 아웃트로·효과음·BGM·끝 여운은 티저에 넣지 않는다."""
    tr = getattr(clip, "teaser_range", None) or []
    if len(tr) < 2:
        return 0.0
    ts, te = float(tr[0]), float(tr[1])
    if not (0.5 <= te - ts <= 15.0):
        return 0.0
    # 티저 자막: 팝업 '맨 앞 티저 자막'에서 확정한 것을 그대로 쓴다. 없으면 편집 자막을 잘라 쓰지 않고
    # 전사 단어로 구간을 새로 짠다 — 본편 줄을 경계에서 자르면 줄 전체 글자가 남아 "어떻게 사함받아요? 몸이"처럼
    # 앞 단어가 빠지고 뒷 단어가 섞였다(2026-10-26 실신고).
    ovs = getattr(clip, "teaser_captions", None) or None
    if not ovs:  # 팝업에서 확정 안 한 티저: 구간을 실제 단어 시각에 맞춘다(팝업에서 확정했으면 이미 맞춘 구간이 저장됨)
        ts, te = snap_teaser_range(ts, te, segments)
    if ovs:  # 절대초 — 혹시 구간 밖으로 나간 줄은 구간 안으로 잘라 넘긴다
        ovs = [dict(o, start=max(ts, float(o["start"])), end=min(te, float(o["end"])))
               for o in ovs if float(o["end"]) > ts + 0.05 and float(o["start"]) < te - 0.05]
    en = getattr(clip, "caption_overrides_en", None) or None
    if en:
        en = [dict(o, start=max(ts, float(o["start"])), end=min(te, float(o["end"])))
              for o in en if float(o["end"]) > ts + 0.05 and float(o["start"]) < te - 0.05]
    t_clip = dataclasses.replace(
        clip, start=ts, end=te, keep_ranges=[], teaser_range=[], trimmed=True,
        caption_overrides=ovs or [], caption_overrides_en=en or [], bgm=None,
    )
    for attr in ("caption_text_fixer", "caption_line_builder"):  # 렌더 직전에 붙이는 임시 속성(필드 아님)은 replace가 안 옮긴다
        if hasattr(clip, attr):
            setattr(t_clip, attr, getattr(clip, attr))
    t_cfg = copy.deepcopy(render_cfg)
    t_cfg.update({"_teaser_pass": True, "video_encoder": encoder, "end_pad_sec": 0.0, "end_audio_fade_sec": 0.08})
    t_cfg["outro"] = {"enabled": False}
    t_cfg["sfx"] = {"enabled": False}
    t_cfg["hook_speedup"] = {"enabled": False}
    t_out = output_path.with_name(output_path.stem + ".teaser.mp4")
    try:
        _render_clip(video_path, segments, t_clip, t_out, t_cfg, captions_cfg)
        dur = _probe_duration(t_out)
        if dur <= 0:
            return 0.0
        list_path = output_path.with_suffix(".tconcat.txt")
        tmp_path = output_path.with_suffix(".withteaser.mp4")

        def _q(p: Path) -> str:
            return "'" + p.resolve().as_posix().replace("'", "'\\''") + "'"

        list_path.write_text(f"file {_q(t_out)}\nfile {_q(output_path)}\n", encoding="utf-8")
        try:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                 "-f", "concat", "-safe", "0", "-i", str(list_path), "-c", "copy", str(tmp_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if proc.returncode != 0 or not tmp_path.exists():
                raise RuntimeError(f"티저 이어붙이기 실패:\n{proc.stderr[-2000:]}")
            tmp_path.replace(output_path)
        finally:
            list_path.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)
        return dur
    finally:
        t_out.unlink(missing_ok=True)
        t_out.with_suffix(".ass").unlink(missing_ok=True)


def _apply_speed(output_path: Path, speed: float, encoder: str, fps: float) -> None:
    """완성본(자막 포함)에 배속을 후처리로 적용한다(영상 setpts + 오디오 atempo, 음정 유지).

    자막이 이미 프레임에 구워진 뒤라 영상과 함께 자연히 배속된다 — 자막 시각을 따로
    계산할 필요가 없어 싱크가 어긋날 수 없다. fps 필터로 CFR을 유지해 이후의 아웃트로
    concat(-c copy, 파라미터 일치 필수)도 안전하다."""
    speed = min(2.0, max(1.0, float(speed)))
    if abs(speed - 1.0) < 0.01:
        return
    tmp = output_path.with_suffix(".spd.mp4")
    video_args = (
        ["-c:v", "h264_qsv", "-global_quality", "23", "-preset", "veryfast"]
        if encoder == "h264_qsv"
        else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
    )
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(output_path),
        "-vf", f"setpts=PTS/{speed:.4f},fps={fps}",
        "-af", f"atempo={speed:.4f}",
        *video_args,
        "-c:a", "aac", "-b:a", "192k",
        str(tmp),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 and encoder == "h264_qsv":
            cmd = cmd[: cmd.index("-c:v")] + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"] + cmd[cmd.index("-c:a") :]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not tmp.exists():
            raise RuntimeError(f"배속 적용 실패:\n{proc.stderr[-2000:]}")
        tmp.replace(output_path)
    finally:
        tmp.unlink(missing_ok=True)


def _add_sfx(output_path: Path, times: list[float], sfx_cfg: dict) -> None:
    """효과음(whoosh)을 지정 시각에 합성해 본 클립 오디오 아래로 믹싱한다(외부 파일 없음).

    게시물의 '효과음은 받는 게 아니라 만든다'처럼 ffmpeg로 직접 합성한다: 핑크노이즈를
    밴드로 걸러 짧게 페이드인/아웃한 '스위시(whoosh)'를 각 시각에 adelay로 배치하고
    amix(normalize=0)로 원 오디오와 섞는다. 비디오는 재인코딩 없이 복사(-c:v copy).

    실패해도 본 렌더는 이미 완성돼 있으므로 호출자가 로그만 남기고 넘어간다."""
    times = sorted({round(max(0.0, t), 2) for t in times})
    if not times:
        return
    vol = float(sfx_cfg.get("volume", 0.35) or 0.35)
    dur = float(sfx_cfg.get("whoosh_dur_sec", 0.45) or 0.45)
    parts = ["[0:a]aformat=sample_rates=48000:channel_layouts=stereo[base]"]
    labels = ["[base]"]
    for i, t in enumerate(times):
        ms = int(round(t * 1000))
        # 핑크노이즈 → 밴드패스(700~6000) → 페이드인/아웃 → 볼륨 → 지연 배치.
        parts.append(
            f"anoisesrc=d={dur:.2f}:c=pink:a=0.9,highpass=f=700,lowpass=f=6000,"
            f"afade=t=in:d=0.08,afade=t=out:st={max(0.0, dur-0.25):.2f}:d=0.25,"
            f"volume={vol:.2f},aformat=sample_rates=48000:channel_layouts=stereo,"
            f"adelay={ms}|{ms}[s{i}]"
        )
        labels.append(f"[s{i}]")
    n = len(labels)
    parts.append(f"{''.join(labels)}amix=inputs={n}:normalize=0:dropout_transition=0[aout]")
    filter_complex = ";".join(parts)
    tmp_path = output_path.with_suffix(".sfx.mp4")
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(output_path),
        "-filter_complex", filter_complex,
        "-map", "0:v", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        str(tmp_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not tmp_path.exists():
            raise RuntimeError(f"효과음 믹싱 실패:\n{proc.stderr[-2000:]}")
        tmp_path.replace(output_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _probe_duration(path: Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return 0.0


def _mix_bgm(output_path: Path, bgm_path: Path, volume: float, offset: float = 0.0) -> None:
    """스튜디오에서 업로드한 배경 음악을 결과물 오디오 아래로 믹싱한다(외부 파일 있음).

    _add_sfx와 같은 ffmpeg amix 패턴: 클립 길이(이미 완성된 output_path의 실제 길이 —
    무음 제거/배속을 다 반영한 최종 길이)에 맞춰 반복재생 후 자르고, 시작/끝을 짧게
    페이드해 튀지 않게 한다. 비디오는 재인코딩하지 않는다(-c:v copy).
    실패해도 본 렌더는 이미 완성돼 있으므로 호출자가 로그만 남기고 넘어간다.

    offset: 스튜디오에서 BGM 막대를 끌어 정한, 배경음악 파일 안에서 재생을 시작할 지점(초).
    입력을 -stream_loop -1로 무한 반복시키므로 그 반복 스트림 위에서 atrim의 시작점만
    옮기면 된다(음원 길이로 나눠 감쌀 필요 없음 — 반복이 무한이라 임의의 양수 오프셋이
    항상 유효하다). 기본 0이면 기존과 완전히 동일한 동작."""
    dur = _probe_duration(output_path)
    if dur <= 0:
        return
    vol = max(0.0, min(1.0, volume))
    off = max(0.0, offset)
    fade_d = min(1.0, dur / 4)
    filter_complex = (
        f"[0:a]aformat=sample_rates=48000:channel_layouts=stereo[base];"
        f"[1:a]aformat=sample_rates=48000:channel_layouts=stereo,"
        f"atrim={off:.3f}:{off + dur:.3f},asetpts=PTS-STARTPTS,volume={vol:.3f},"
        f"afade=t=in:d={fade_d:.2f},afade=t=out:st={max(0.0, dur - fade_d):.2f}:d={fade_d:.2f}[bgm];"
        f"[base][bgm]amix=inputs=2:normalize=0:dropout_transition=0[aout]"
    )
    tmp_path = output_path.with_suffix(".bgm.mp4")
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-i", str(output_path),
        "-stream_loop", "-1", "-i", str(bgm_path),
        "-filter_complex", filter_complex,
        "-map", "0:v", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-t", f"{dur:.3f}",
        str(tmp_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not tmp_path.exists():
            raise RuntimeError(f"배경 음악 믹싱 실패:\n{proc.stderr[-2000:]}")
        tmp_path.replace(output_path)
    finally:
        tmp_path.unlink(missing_ok=True)


# 소스 하단 크롭 기본값. 렌더(_build_card_filter_complex)와 편집 미리보기(web_app)가
# 서로 다른 기본값을 쓰면 config에 이 키가 없을 때 미리보기와 결과물이 어긋난다 — 반드시
# 이 상수 하나만 참조할 것.
SOURCE_CROP_BOTTOM_PCT_DEFAULT = 0.08


def card_source_video_filter(card: dict, vbw: int, vbh: int, pan_x_expr: str = "") -> str:
    """소스 프레임을 카드 영상 박스 크기로 만드는 crop+scale 필터 체인.

    실제 렌더(_build_card_filter_complex)와 편집 미리보기(web_app.clip_preview_frame)가
    이 함수 하나를 공유한다 — 각자 문자열을 복제하면 fill_mode/크롭 기본값이 조금만
    어긋나도 '편집 화면에서 본 프레임 ≠ 결과물'이 된다.

    pan_x_expr가 주어지면(cover 모드) 중앙 고정 크롭 대신 그 x 표현식으로 크롭을 움직여
    화자 얼굴을 따라간다(facetrack). 미리보기는 pan_x_expr 없이 호출해 중앙 크롭을 보인다."""
    parts = []
    pct = card.get("source_crop_bottom_pct", SOURCE_CROP_BOTTOM_PCT_DEFAULT)
    if pct > 0:
        parts.append(f"crop=iw:ih*{1 - pct}:0:0")
    if card.get("fill_mode", "cover") == "cover":
        # 박스를 꽉 채우도록 확대 후 박스 크기로 잘라낸다. 기본은 중앙(좌우 빈 배경만 트리밍),
        # facetrack이 있으면 x를 시간에 따라 움직여 화자를 따라간다.
        if pan_x_expr:
            parts.append(
                f"scale={vbw}:{vbh}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={vbw}:{vbh}:x='{pan_x_expr}':y=0"
            )
        else:
            parts.append(
                f"scale={vbw}:{vbh}:force_original_aspect_ratio=increase:flags=lanczos,crop={vbw}:{vbh}"
            )
    else:
        # fit: 원본 가로세로 비율 그대로(옆을 안 자름). vbh가 이미 그 비율로 계산됨.
        parts.append(f"scale={vbw}:{vbh}:flags=lanczos")
    return ",".join(parts)


def _compute_card_video_box_height(card: dict, source_resolution: tuple[int, int]) -> int:
    """영상 박스 높이를 결정한다.

    - fill_mode == "cover"(기본): 세로가 확 큰 소스(16:9)를 카드에 작게 letterbox하면
      화면 절반이 빈 흰 여백이 되어 "유튜브 쇼츠 같지 않고 하단이 텅 빈" 문제가 생긴다.
      그래서 config의 video_box_aspect(가로:세로 비, 예 [4,3])로 박스를 크게 잡고, 소스는
      좌우의 빈 배경만 살짝 잘라(cover) 박스를 꽉 채운다. 설교자는 화면 중앙에 있으므로
      좌우를 조금 잘라도 잘리지 않는다.
    - fill_mode == "fit": 원본 가로세로 비율을 그대로 유지(옛 동작, 옆을 안 자름).
    """
    vbw = card["video_box_width"]
    fill_mode = card.get("fill_mode", "cover")
    if fill_mode == "cover":
        aspect = card.get("video_box_aspect", [4, 3])
        return round(vbw * aspect[1] / aspect[0])
    source_crop_bottom_pct = card.get("source_crop_bottom_pct", SOURCE_CROP_BOTTOM_PCT_DEFAULT)
    src_w, src_h = source_resolution
    effective_src_h = src_h * (1 - source_crop_bottom_pct)
    return round(vbw * effective_src_h / src_w)


def _compute_card_video_box_y(card: dict, resolution: tuple[int, int], vbh: int) -> int:
    """영상 박스를 제목 영역과 캡션 영역을 제외한 나머지 중간 공간에 수직 중앙 정렬한다.
    (원본 비율을 유지하면 박스 높이가 짧아지는데, 고정된 y좌표에 그대로 두면 제목 바로
    아래 붙어서 아래쪽에 여백만 커 보인다 — 사용자 요청으로 중앙 정렬로 변경.)"""
    _, h = resolution
    title_h = card.get("title_area_height", 200)
    caption_h = card.get("caption_area_height", 380)
    available = h - title_h - caption_h
    return title_h + max(0, (available - vbh) // 2)


def _build_card_filter_complex(
    render_cfg: dict,
    captions_cfg: dict,
    resolution: tuple[int, int],
    clip_duration: float,
    select_expr: str | None,
    ass_path_ff: str,
    font_dir: str,
    source_fps: float,
    vbh: int,
    vby: int,
    speedup: tuple[float, float] | None = None,
    pan_x_expr: str = "",
) -> tuple[str, str]:
    """카드형 레이아웃(흰 배경 + 둥근 모서리 영상 박스): filter_complex 문자열과
    최종 비디오 출력 라벨을 반환한다.
    blur/crop/pad와 달리 흰 배경을 합성해야 해서 단순 -vf 체인이 아니라 filter_complex가 필요하다.

    color 소스의 fps를 소스 영상과 반드시 맞춰야 한다 (fps=25 기본값과 실제 소스 fps가
    다르면 overlay가 두 입력의 프레임레이트를 맞추는 과정에서 길이가 틀어질 수 있음 —
    이미 zoompan에서 같은 이유로 길이가 늘어나는 버그를 겪었으므로 여기서도 명시적으로 맞춘다).

    둥근 모서리는 매 프레임 geq를 돌리지 않고, 미리 구워둔 마스크 이미지를 alphamerge로
    입힌다 (마스크는 입력 1번, `-loop 1 -i mask.png`로 별도 추가되어야 함 — render_clip 참고).

    vbh/vby(영상 박스 높이/y좌표)는 호출자가 미리 계산해서 넘긴다 (build_ass_for_clip의
    캡션 위치 계산과 같은 값을 써야 하므로 한 곳에서만 계산한다).
    """
    w, h = resolution
    card = render_cfg["card_layout"]
    vbw = card["video_box_width"]
    vbx = (w - vbw) // 2
    video_parts = []
    if select_expr:
        video_parts.append(f"select='{select_expr}'")
        video_parts.append("setpts=N/FRAME_RATE/TB")
    elif speedup:
        # 훅 배속: 초반 f초를 k배로 감는 시간 워프(초 단위 T). setpts는 select와 동시엔 안
        # 온다(warp는 keep_segments 없을 때만 활성). captions.warp_time과 동일한 식이어야 함.
        f, k = speedup
        video_parts.append(f"setpts='(if(lt(T,{f}),T/{k},{f}/{k}+(T-{f})))/TB'")
    video_parts.append(card_source_video_filter(card, vbw, vbh, pan_x_expr))
    video_chain = ",".join(video_parts)

    filter_complex = (
        f"[0:v]{video_chain}[rgbsrc];"
        f"[1:v]format=gray[maskgray];"
        f"[rgbsrc][maskgray]alphamerge[rounded];"
        f"color=white:s={w}x{h}:d={clip_duration}:r={source_fps}[cardbg];"
        f"[cardbg][rounded]overlay={vbx}:{vby}[composited]"
    )
    if captions_cfg.get("enabled", True):
        filter_complex += f";[composited]subtitles='{ass_path_ff}':fontsdir='{font_dir}'[vout]"
        return filter_complex, "[vout]"
    return filter_complex, "[composited]"


def _ken_burns_filter(resolution: tuple[int, int], zoom_per_sec: float, fps: float) -> str:
    """이미 9:16으로 합성된 최종 프레임에 미세한 줌인 효과를 사후 적용한다.

    주의: crop 필터는 w/h를 프레임마다(eval=frame) 다시 계산하는 옵션 자체가 없어
    시간 가변 줌에 쓸 수 없다 (x/y만 프레임마다 재계산 가능). 그래서 zoompan을 쓰되,
    d=1(입력 프레임 하나당 출력 프레임도 하나)로 못박고 zoompan 내부에 유지되는
    자기참조 변수 'zoom'을 프레임마다 조금씩 늘리는 방식으로, 프레임 수/길이를
    전혀 바꾸지 않으면서 부드러운 줌인을 만든다. (d에 총 프레임 수를 넣으면
    입력 프레임 하나당 그만큼 프레임을 복제해버려 영상이 크게 길어지는 버그가 남.)"""
    w, h = resolution
    increment = zoom_per_sec / fps
    zoom_expr = f"zoom+{increment}"
    return (
        f"zoompan=z='{zoom_expr}':d=1:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps}"
    )


def _build_video_filter(
    render_cfg: dict,
    captions_cfg: dict,
    resolution: tuple[int, int],
    select_expr: str | None,
    ass_path_ff: str,
    font_dir: str,
    source_fps: float,
) -> str:
    parts = []
    if select_expr:
        parts.append(f"select='{select_expr}'")
        parts.append("setpts=N/FRAME_RATE/TB")
    parts.append(_vertical_transform(
        render_cfg.get("background_mode", "blur"), resolution, render_cfg.get("pad_color", "white")
    ))
    ken_burns = render_cfg.get("ken_burns", {})
    if ken_burns.get("enabled", False):
        # 9:16으로 합성된 최종 프레임에 대해 줌인 (blur/crop 어느 모드든 동일하게 적용 가능)
        parts.append(_ken_burns_filter(resolution, ken_burns.get("zoom_per_sec", 0.008), source_fps))
    if captions_cfg.get("enabled", True):
        parts.append(f"subtitles='{ass_path_ff}':fontsdir='{font_dir}'")
    return ",".join(parts)


def _effective_render_cfg(clip: Clip, render_cfg: dict) -> dict:
    """클립별 화면모드(fill_mode)·얼굴추적(cover 강제)을 반영한 render 설정.
    렌더와 실제결과 미리보기가 같은 함수를 써야 '미리보기 ≠ 결과물'이 안 생긴다."""
    clip_fill = getattr(clip, "fill_mode", "") or ""
    if clip_fill:
        render_cfg = {**render_cfg, "card_layout": {**render_cfg.get("card_layout", {}), "fill_mode": clip_fill}}
    # 얼굴 추적 리프레이밍은 cover 크롭에서만 의미가 있다(fit은 옆을 안 자름) → 켜지면 cover 강제.
    if render_cfg.get("facetrack"):
        render_cfg = {**render_cfg, "card_layout": {**render_cfg.get("card_layout", {}), "fill_mode": "cover"}}
    return render_cfg


def _resolve_card_layout(render_cfg: dict, resolution: tuple[int, int], source_resolution: tuple[int, int]) -> dict | None:
    """카드형이면 영상 박스 높이/y를 채운 card_layout, 아니면 None.
    자막 위치 계산(build_ass_for_clip)과 실제 필터(_build_card_filter_complex)가 반드시
    같은 값을 써야 캡션이 영상 박스 바로 아래에 정확히 붙는다 — 그래서 한 곳에서만 계산."""
    if render_cfg.get("background_mode", "blur") != "card":
        return None
    card = render_cfg["card_layout"]
    vbh = _compute_card_video_box_height(card, source_resolution)
    vby = _compute_card_video_box_y(card, resolution, vbh)
    return {**card, "video_box_height": vbh, "video_box_y": vby}


TRUTH_LEAD_SEC = 0.6  # 정지화면 타임라인에서 자막을 찍는 시점. 페이드인(\fad, 300ms 이하)이 끝난 뒤.


def render_truth_frame(
    video_path: Path,
    segments: list[Segment],
    clip: Clip,
    render_cfg: dict,
    captions_cfg: dict,
    at_sec: float,
    out_path: Path,
) -> Path:
    """클립의 절대시각 at_sec 화면을 **실제 렌더와 같은 ASS·같은 카드 필터**로 한 장 그린다.

    왜 있나: 편집기 미리보기는 CSS로 다시 그린 근사치라 결과물과 어긋날 수 있다. 이 함수는
    render_clip이 쓰는 build_clip_ass / _build_card_filter_complex / _build_video_filter를
    그대로 호출하므로 '정의상' 결과물과 같다. 두 단계로 나눈 이유: 원본을 클립 시작부터
    필터링해 t초 프레임까지 가면 수십 초가 걸린다. 대신 (1) at_sec 원본 프레임 한 장만
    빠르게 뽑고 (2) 그 정지화면을 입력으로 카드 필터+자막을 입힌다. ASS는 at_sec에 뜰
    이벤트가 정지화면 타임라인의 TRUTH_LEAD_SEC에 오도록 shift_ass_times로 이동한다.

    생략하는 것: 무음 제거/keep_ranges(프레임 한 장엔 무관), 훅 배속, 무음 기반 단어 싱크
    보정(카라오케 강조 단어가 ±0.3초 다를 수 있음). 위치·크기·글꼴·박스·색은 전부 실제와 동일."""
    resolution = tuple(render_cfg.get("resolution", [1080, 1920]))
    render_cfg = _effective_render_cfg(clip, render_cfg)
    is_card = render_cfg.get("background_mode", "blur") == "card"
    source_resolution = _probe_resolution(video_path) if is_card else (0, 0)
    card_layout = _resolve_card_layout(render_cfg, resolution, source_resolution)

    ass = build_clip_ass(segments, clip, render_cfg, captions_cfg, resolution, card_layout, None, None, None)
    rel = max(0.0, min(clip.end - clip.start, at_sec - clip.start))
    ass = shift_ass_times(ass, TRUTH_LEAD_SEC - rel)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path = out_path.with_suffix(".ass")
    ass_path.write_text(ass, encoding="utf-8")
    ass_path_ff = str(ass_path).replace("\\", "/").replace(":", "\\:")
    from src.fonts import default_font_dir_for_ass
    font_dir = default_font_dir_for_ass()

    # 1) at_sec 원본 프레임 한 장 (입력 시크라 즉시)
    raw = out_path.with_suffix(".raw.png")
    proc = subprocess.run([
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", f"{at_sec:.3f}", "-i", str(video_path), "-frames:v", "1", str(raw),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0 or not raw.exists():
        raise RuntimeError(f"원본 프레임 추출 실패:\n{proc.stderr[-1500:]}")

    # 2) 정지화면을 fps짜리 짧은 스트림으로 돌려 실제 필터 체인을 통과시키고 LEAD 시점 프레임만 저장
    fps = 25.0
    dur = TRUTH_LEAD_SEC + 0.5
    cmd = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
           "-loop", "1", "-framerate", str(fps), "-t", str(dur), "-i", str(raw)]
    pick = f"select='gte(t,{TRUTH_LEAD_SEC})'"
    try:
        if is_card:
            mask_path = _get_or_create_rounded_mask(
                card_layout["video_box_width"], card_layout["video_box_height"], card_layout["corner_radius"]
            )
            cmd += ["-loop", "1", "-framerate", str(fps), "-t", str(dur), "-i", str(mask_path)]
            fc, vout = _build_card_filter_complex(
                render_cfg, captions_cfg, resolution, dur, None, ass_path_ff, font_dir, fps,
                card_layout["video_box_height"], card_layout["video_box_y"],
            )
            fc += f";{vout}{pick}[truth]"
            cmd += ["-filter_complex", fc, "-map", "[truth]"]
        else:
            vf = _build_video_filter(render_cfg, captions_cfg, resolution, None, ass_path_ff, font_dir, fps)
            cmd += ["-vf", f"{vf},{pick}"]
        cmd += ["-frames:v", "1", "-q:v", "2", str(out_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"실제결과 프레임 합성 실패:\n{proc.stderr[-1500:]}")
    finally:
        raw.unlink(missing_ok=True)
        ass_path.unlink(missing_ok=True)  # 미리보기용 임시 자막 — 안 지우면 볼 때마다 쌓인다
    return out_path


def _clip_font_style(clip: Clip) -> dict:
    """클립의 글꼴/자막 스타일 필드를 build_ass_for_clip의 font_style 딕셔너리로 모은다.
    렌더(render_clip)와 실제결과 미리보기(render_truth_frame)가 같은 함수를 써야
    미리보기 스타일 ≠ 결과물 스타일이 생기지 않는다."""
    return {
        "title_font": getattr(clip, "title_font", "") or "",
        "title_size": getattr(clip, "title_size", 0) or 0,
        "title_align": getattr(clip, "title_align", "") or "",
        "title_spacing": getattr(clip, "title_spacing", 0.0) or 0.0,
        "caption_font": getattr(clip, "caption_font", "") or "",
        "caption_size": getattr(clip, "caption_size", 0) or 0,
        "caption_size_en": getattr(clip, "caption_size_en", 0) or 0,
        "caption_align": getattr(clip, "caption_align", "") or "",
        "caption_spacing": getattr(clip, "caption_spacing", 0.0) or 0.0,
        "caption_text_color": getattr(clip, "caption_text_color", "") or "",
        "caption_box": bool(getattr(clip, "caption_box", False)),
        "caption_box_color": getattr(clip, "caption_box_color", "") or "#000000",
        "caption_box_opacity": getattr(clip, "caption_box_opacity", 0.55),
        "caption_box_radius": getattr(clip, "caption_box_radius", 40.0),
        "caption_box_width_pct": getattr(clip, "caption_box_width_pct", 28.0),
        "caption_box_height_pct": getattr(clip, "caption_box_height_pct", 28.0),
        "caption_box_offset_x": getattr(clip, "caption_box_offset_x", 0.0),
        "caption_box_offset_y": getattr(clip, "caption_box_offset_y", 0.0),
        "caption_bold": bool(getattr(clip, "caption_bold", True)),
        "caption_italic": bool(getattr(clip, "caption_italic", False)),
        "caption_underline": bool(getattr(clip, "caption_underline", False)),
        "caption_text_opacity": getattr(clip, "caption_text_opacity", 1.0),
        "caption_outline_enabled": bool(getattr(clip, "caption_outline_enabled", True)),
        "caption_outline_color": getattr(clip, "caption_outline_color", "") or "",
        "caption_outline_width": getattr(clip, "caption_outline_width", -1.0),
        "caption_glow": bool(getattr(clip, "caption_glow", False)),
        "caption_glow_color": getattr(clip, "caption_glow_color", "") or "",
    }


def build_clip_ass(
    segments: list[Segment],
    clip: Clip,
    render_cfg: dict,
    captions_cfg: dict,
    resolution: tuple[int, int],
    card_layout: dict | None,
    keep_segments: list[tuple[float, float]] | None,
    voice_silences: list[tuple[float, float]] | None,
    hook_speedup: tuple[float, float] | None,
) -> str:
    """이 클립의 최종 ASS 자막 문자열. render_clip에서 분리한 이유: 실제결과 미리보기
    (render_truth_frame)가 **완전히 같은** 인자로 같은 ASS를 만들어야 하기 때문이다.
    여기서 인자 하나만 어긋나도 '미리보기 ≠ 결과물'이 다시 생긴다 — 이 함수 밖에서
    build_ass_for_clip을 직접 부르지 말 것."""
    return build_ass_for_clip(
        segments=segments,
        clip_start=clip.start,
        clip_end=clip.end,
        config_captions=captions_cfg,
        config_hook=render_cfg.get("hook", {"enabled": False}),
        resolution=resolution,
        hook_text=clip.title,
        card_layout=card_layout,
        keep_segments=keep_segments,
        title_offset_x=clip.title_offset_x,
        title_offset_y=clip.title_offset_y,
        caption_offset_x=clip.caption_offset_x,
        caption_offset_y=clip.caption_offset_y,
        caption_overrides=getattr(clip, "caption_overrides", None) or None,
        # 자동 자막 교정(추임새 제거·문맥 교정): main.render_selected가 설교 클립에 임시 속성으로 붙인다(직렬화 안 됨).
        text_fixer=getattr(clip, "caption_text_fixer", None),
        line_builder=getattr(clip, "caption_line_builder", None),
        font_style=_clip_font_style(clip),
        voice_silences=voice_silences,
        hook_speedup=hook_speedup,
        # 자막 형광 강조 대상: 클립의 명시적 강조어(caption_highlights)를 우선하고,
        # 없으면 성경 고유명사(keywords)로 폴백한다. captions.highlight_keywords_enabled로 on/off.
        highlight_keywords=(
            (getattr(clip, "caption_highlights", None) or getattr(clip, "keywords", None) or [])
        ),
        # 이중언어(한글 아래 영어): render_selected(caption_lang="bilingual")일 때만 켜진다.
        # 한국어(caption_overrides)는 그대로 두고 영어 번역 트랙을 같은 줄에 작게 이어붙인다.
        bilingual_overrides=(
            getattr(clip, "caption_overrides_en", None) if render_cfg.get("caption_bilingual") else None
        ),
        free_texts=getattr(clip, "free_texts", None) or None,
        # 편집기에서 '영어 자막 만들기'를 미리 안 눌러 caption_overrides_en이 없어도(사용자
        # 신고 2026-09-08: "영어 자막 눌렀는데도 같이 안 나오네"), 이중언어/영어전용을
        # 골랐으면 지금 확정된 자막을 그 자리에서 번역해 붙인다(captions.build_ass가 처리).
        auto_translate_bilingual=bool(render_cfg.get("caption_bilingual")),
        # caption_overrides_en이 이미 있었으면 main.py가 caption_overrides를 그걸로 이미
        # 바꿔치기했다(기존 경로) — 그 경우까지 또 번역을 돌리면 이미 영어인 텍스트를
        # 다시 "번역"하느라 헛돈다. 번역이 없던 클립에만 즉석 번역을 켠다.
        auto_translate_en_only=(
            bool(render_cfg.get("caption_en_only"))
            and not getattr(clip, "caption_overrides_en", None)
        ),
        auto_translate_model=render_cfg.get("caption_translate_model", "") or "",
    )



def _replace_with_retry(src: Path, dst: Path, attempts: int = 5, delay_sec: float = 0.4) -> None:
    for i in range(attempts):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise RuntimeError(
                    f"완성한 영상을 {dst.name}으로 옮기지 못했습니다. 그 파일을 열어둔 "
                    f"미리보기·플레이어를 닫고 다시 만들어 주세요."
                ) from None
            time.sleep(delay_sec)

def render_clip(
    video_path: Path,
    segments: list[Segment],
    clip: Clip,
    final_output_path: Path,
    render_cfg: dict,
    captions_cfg: dict,
) -> None:
    """클립 하나를 렌더한다(실패하면 임시 파일을 치우고 예외를 그대로 올린다)."""
    tmp_mp4 = final_output_path.with_suffix(".rendering.mp4")
    try:
        _render_clip(video_path, segments, clip, final_output_path, render_cfg, captions_cfg)
    except BaseException:
        # 실패한 렌더의 .rendering.mp4/.ass를 남기면 재시도할 때마다 clips 폴더에 쌓인다.
        tmp_mp4.unlink(missing_ok=True)
        tmp_mp4.with_suffix(".ass").unlink(missing_ok=True)
        raise


def _render_clip(
    video_path: Path,
    segments: list[Segment],
    clip: Clip,
    final_output_path: Path,
    render_cfg: dict,
    captions_cfg: dict,
) -> None:
    """클립 하나를 렌더한다. 결과는 final_output_path.

    전 과정을 임시 파일(.rendering.mp4)에서 하고 마지막에만 final로 옮긴다. 예전엔 최종
    경로에 직접 쓴 뒤 배속→효과음→BGM→아웃트로를 **같은 파일에 제자리 변형**해서,
    중간 단계에서 죽으면 전에 잘 나왔던 클립이 깨진 채 남았다. 게다가 그 경로가 그대로
    /media 다운로드 경로라 쓰는 중에 받으면 깨진 파일을 받았다."""
    output_path = final_output_path.with_suffix(".rendering.mp4")
    output_path.unlink(missing_ok=True)
    resolution = tuple(render_cfg.get("resolution", [1080, 1920]))
    # 컷 경계를 실제 소리의 틈에 맞춘다(src/cut_snap.py). 굽는 동안만 쓰는 사본에 적용하고 clips.json엔 저장하지
    # 않는다 — 다시 구워도 같은 입력에서 같은 결과가 나오고, 편집기의 구간 값이 구울 때마다 흘러가지 않는다.
    # 사용자가 직접 자른 클립·찬양·티저는 건드리지 않는다.
    if (
        (render_cfg.get("acoustic_snap") or {}).get("enabled", True)
        and not render_cfg.get("_teaser_pass")
        and not getattr(clip, "trimmed", False)
        and getattr(clip, "clip_type", "sermon") != "praise"
    ):
        try:
            from src.cut_snap import snap_clip_to_quiet

            _ns, _ne, _nk = snap_clip_to_quiet(video_path, clip)
            _ok = [list(map(float, r)) for r in (getattr(clip, "keep_ranges", None) or [])]
            if (_ns, _ne) != (float(clip.start), float(clip.end)) or (_nk and _nk != _ok):
                print(f"[render] 소리 틈 스냅: {clip.start:.2f}~{clip.end:.2f} {_ok} -> {_ns:.2f}~{_ne:.2f} {_nk}", flush=True)
                clip = copy.copy(clip)
                clip.start, clip.end = _ns, _ne
                if _nk:
                    clip.keep_ranges = _nk
        except Exception:  # noqa: BLE001 - 스냅 실패는 원래 경계로 굽는다
            traceback.print_exc()
    duration = clip.end - clip.start
    render_cfg = _effective_render_cfg(clip, render_cfg)

    silences: list[tuple[float, float]] = []
    keep_gap = 0.15
    tighten = render_cfg.get("tighten_pauses") or {}
    if render_cfg.get("remove_silence", True):
        silences = _detect_silences(
            video_path,
            clip.start,
            clip.end,
            render_cfg.get("silence_threshold_db", -35),
            render_cfg.get("silence_min_duration_sec", 0.6),
        )
    elif tighten.get("enabled") and getattr(clip, "clip_type", "sermon") != "praise":
        # 쉼 조이기(2026-12-29): 긴 쉼만 골라 keep_sec만 남기고 줄인다. 강조 호흡(1초 안팎)은 그대로 둔다.
        # 실측: 우리 클립은 1초+ 쉼이 클립마다 1~7곳(최장 3.4초)이고 말 밀도가 초당 3.3~4.2자,
        # 좋아요 1만+ 설교 쇼츠 58개는 중앙값 6.2자·2.5초+ 쉼 없음 46/58.
        keep_gap = float(tighten.get("keep_sec", 0.5))
        silences = _detect_silences(
            video_path, clip.start, clip.end,
            render_cfg.get("silence_threshold_db", -35),
            float(tighten.get("min_pause_sec", 1.0)),
        )
    # 자막 생성보다 먼저 계산해야 한다: 무음 제거로 영상 타임라인이 압축되는데,
    # 자막 타임스탬프도 똑같이 압축해서 리매핑하지 않으면 뒤로 갈수록 자막이 밀린다.
    silence_keep = _build_keep_segments(duration, silences, keep_gap) if silences else None
    # 확인 팝업에서 분할·삭제한 구간(keep_ranges)이 있으면 무음 제거와 합쳐 최종 남길 구간을 만든다.
    source_fps = _probe_fps(video_path)
    keep_segments = _combine_keep(
        duration, clip.start, getattr(clip, "keep_ranges", None) or None, silence_keep, fps=source_fps
    )

    is_card = render_cfg.get("background_mode", "blur") == "card"
    source_resolution = _probe_resolution(video_path) if is_card else (0, 0)
    card_layout = _resolve_card_layout(render_cfg, resolution, source_resolution)

    # 자막 싱크 교정용 무음 지도: Whisper가 쉼(pause)을 다음 단어 발화 시간에 흡수해
    # 자막이 실제 말보다 1~2초 먼저 뜨는 문제(실측)를, 실제 오디오의 무음 구간으로
    # 단어 start를 교정해 잡는다. remove_silence(-35dB/1.2s)와 별개로, 짧은 쉼까지
    # 잡도록 더 민감한 값(-32dB/0.3s)을 쓴다. ffmpeg 한 번이라 클립당 2~3초면 끝난다.
    voice_silences: list[tuple[float, float]] | None = None
    if captions_cfg.get("enabled", True):
        # 편집 자막(caption_overrides) 경로에도 적용한다: 카라오케 단어 시각은 어느 경로든
        # 전사 단어를 쓰므로, 여기서 빼면 편집 클립만 "자막이 말보다 빠른" 문제가 남는다
        # (실제 신고된 잔존 싱크 문제의 원인 중 하나).
        voice_silences = _detect_silences(video_path, clip.start, clip.end, -32.0, 0.3)

    # 훅 배속: 초반 first_sec초를 factor배로 빠르게(card + 분할/무음제거 안 한 클립에서만).
    hs_cfg = render_cfg.get("hook_speedup") or {}
    _hs_first = float(hs_cfg.get("first_sec", 0) or 0)
    _hs_factor = float(hs_cfg.get("factor", 1.0) or 1.0)
    warp_active = bool(
        is_card and hs_cfg.get("enabled") and _hs_factor > 1.0 and _hs_first > 0
        and not keep_segments and duration > _hs_first + 0.5
    )
    hook_speedup = (_hs_first, _hs_factor) if warp_active else None
    # 배속 후 실제 본문 길이(warp_time(duration))
    warped_dur = (_hs_first / _hs_factor + (duration - _hs_first)) if warp_active else duration

    ass_path = output_path.with_suffix(".ass")
    ass_content = build_clip_ass(
        segments, clip, render_cfg, captions_cfg, resolution, card_layout,
        keep_segments, voice_silences, hook_speedup,
    )
    ass_path.write_text(ass_content, encoding="utf-8")

    # 편집기에서 고른 글꼴이 어느 폴더에 있든 libass가 찾도록 모든 폰트를 모은 통합 폴더를 fontsdir로 넘긴다.
    from src.fonts import default_font_dir_for_ass

    font_dir = default_font_dir_for_ass()
    ass_path_ff = str(ass_path).replace("\\", "/").replace(":", "\\:")

    select_expr = None
    audio_filter = None
    if keep_segments:
        select_expr = _video_select_expr(keep_segments)
        audio_filter = _audio_keep_filter(keep_segments)

    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", str(clip.start), "-to", str(clip.end), "-i", str(video_path),
    ]

    # 클립 끝 여운: 마지막 프레임을 정지(tpad clone)시키고 오디오엔 무음(apad)을 덧붙여
    # 문장이 끝나자마자 뚝 끊기는 느낌을 없앤다. 영상·오디오 둘 다 같은 길이만큼 늘려야
    # (-shortest / 기본 종료 조건에서) 여운이 잘리지 않는다.
    end_pad = float(render_cfg.get("end_pad_sec", 0.0) or 0.0)
    vpad_vf = f"tpad=stop_mode=clone:stop_duration={end_pad}" if end_pad > 0 else None
    apad_af = f"apad=pad_dur={end_pad}" if end_pad > 0 else None

    # 끝 소리 페이드아웃: 본 영상이 끝나고 로고(아웃트로)로 넘어갈 때 소리가 뚝 끊기지 않게
    # 마지막 구간을 부드럽게 줄인다(사용자 요청, 2026-09-03). 무음 여운(end_pad) 시작 직전에
    # 걸어서, 말끝 → 페이드 → 무음 여운 → 로고로 자연스럽게 이어진다.
    # 끝 페이드는 '말이 끝난 뒤 남은 여유'에만 건다(end_fade_sec 주석). 티저는 호출부가 준 짧은 값 그대로.
    fade_cfg = float(render_cfg.get("end_audio_fade_sec", 0.6) or 0.0)
    fade_d = fade_cfg if render_cfg.get("_teaser_pass") else end_fade_sec(
        fade_cfg, speech_tail_sec(segments, clip.start, clip.end)
    )
    content_dur = (
        sum(e - s for s, e in keep_segments) if keep_segments else warped_dur
    )
    afade_af = (
        f"afade=t=out:st={max(0.0, content_dur - fade_d):.3f}:d={fade_d:.3f}"
        if fade_d > 0 else None
    )
    afade_in_af = f"afade=t=in:st=0:d={CLIP_FADE_IN_SEC}"

    def _join_af(base: str | None) -> list[str]:
        chain = ",".join(p for p in (base, afade_in_af, afade_af, apad_af) if p)
        return ["-af", chain] if chain else []

    # 얼굴 추적 팬 표현식(cover 크롭용): 켜져 있고 cover일 때만 계산한다. 실패/저검출이면
    # 빈 문자열 → 중앙 크롭 폴백(기존 동작). select(무음 제거)로 시간축이 바뀌면 팬 시각이
    # 어긋나므로 keep_segments가 있으면 적용하지 않는다(안전).
    pan_x_expr = ""
    if is_card and render_cfg.get("facetrack") and card_layout.get("fill_mode", "cover") == "cover" \
            and not keep_segments and not warp_active:
        try:
            from src.facetrack import compute_face_centers, build_crop_x_expr

            src_w, src_h = source_resolution
            bottom_pct = card_layout.get("source_crop_bottom_pct", SOURCE_CROP_BOTTOM_PCT_DEFAULT)
            eff_h = src_h * (1 - bottom_pct)
            vbw_ = card_layout["video_box_width"]
            vbh_ = card_layout["video_box_height"]
            factor = max(vbw_ / src_w, vbh_ / max(1.0, eff_h))
            scaled_w = src_w * factor
            max_x = scaled_w - vbw_
            if max_x > 2:
                centers = compute_face_centers(video_path, clip.start, clip.end)
                pan_x_expr = build_crop_x_expr(centers, scaled_w, vbw_, max_x)
        except Exception:  # noqa: BLE001 - 얼굴 추적 실패는 치명적이지 않음(중앙 크롭 폴백)
            traceback.print_exc()
            pan_x_expr = ""
    if is_card:
        mask_path = _get_or_create_rounded_mask(
            card_layout["video_box_width"], card_layout["video_box_height"], card_layout["corner_radius"]
        )
        cmd += ["-loop", "1", "-i", str(mask_path)]  # 입력 1번: 둥근 모서리 마스크 이미지
        # color 배경 길이도 배속된 본문 길이에 맞춘다(warp 시 duration보다 짧아짐).
        filter_complex, vout_label = _build_card_filter_complex(
            render_cfg, captions_cfg, resolution, warped_dur, select_expr, ass_path_ff, font_dir,
            source_fps, card_layout["video_box_height"], card_layout["video_box_y"],
            speedup=hook_speedup, pan_x_expr=pan_x_expr,
        )
        if vpad_vf:
            filter_complex += f";{vout_label}{vpad_vf}[vpad]"
            vout_label = "[vpad]"
        cmd += ["-filter_complex", filter_complex, "-map", vout_label]
        if warp_active:
            # 오디오도 초반 f초만 k배(atempo, 피치 유지) 후 나머지와 concat → afade/apad 적용.
            f, k = hook_speedup
            a_post = ",".join(p for p in (afade_in_af, afade_af, apad_af) if p)
            afx = (
                f"[0:a]atrim=0:{f},asetpts=PTS-STARTPTS,atempo={k}[hsa0];"
                f"[0:a]atrim=start={f},asetpts=PTS-STARTPTS[hsa1];"
                f"[hsa0][hsa1]concat=n=2:v=0:a=1[hsac]"
            )
            filter_complex += ";" + afx
            if a_post:
                filter_complex += f";[hsac]{a_post}[aout]"
                aout_label = "[aout]"
            else:
                aout_label = "[hsac]"
            # filter_complex를 이미 cmd에 넣었으므로 문자열을 갱신해 재지정한다.
            fc_idx = cmd.index("-filter_complex") + 1
            cmd[fc_idx] = filter_complex
            cmd += ["-map", aout_label, "-shortest"]
        else:
            cmd += _join_af(audio_filter)
            # 마스크 입력(-loop 1)이 무한 스트림이라 -shortest 없이는 ffmpeg가 멈출 시점을 몰라
            # 인코딩이 끝나지 않는다. 반드시 필요. (tpad/apad로 영상·오디오 둘 다 +end_pad가 되어
            # -shortest가 여운을 자르지 않는다.)
            cmd += ["-map", "0:a", "-shortest"]
    else:
        video_filter = _build_video_filter(
            render_cfg, captions_cfg, resolution, select_expr, ass_path_ff, font_dir, source_fps
        )
        if vpad_vf:
            video_filter += f",{vpad_vf}"
        cmd += ["-vf", video_filter]
        cmd += _join_af(audio_filter)

    # 인코더: 이 PC엔 Intel Arc iGPU가 있어 h264_qsv 하드웨어 인코딩이 가능하다(실측 인코딩
    # 17~28초 → 수 초). 쇼츠는 플랫폼이 재인코딩하므로 화질 차이는 체감 없음. QSV가 드라이버
    # 문제 등으로 실패하면 자동으로 libx264(소프트웨어)로 다시 인코딩한다.
    encoder = render_cfg.get("video_encoder", "h264_qsv")
    if encoder == "h264_qsv":
        video_args = ["-c:v", "h264_qsv", "-global_quality", "23", "-preset", "veryfast"]
    else:
        # preset slow/crf16은 화질은 최고지만 클립 하나에 1~2분씩 걸려 렌더가 느렸다.
        # crf 20/veryfast면 체감 화질 차이 없이 인코딩이 5~8배 빠르다(속도 우선).
        video_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
    tail = ["-c:a", "aac", "-b:a", "192k", str(output_path)]

    proc = subprocess.run(cmd + video_args + tail, capture_output=True, text=True, encoding="utf-8", errors="replace")
    used_encoder = encoder
    if proc.returncode != 0 and encoder == "h264_qsv":
        fallback_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
        proc = subprocess.run(cmd + fallback_args + tail, capture_output=True, text=True, encoding="utf-8", errors="replace")
        used_encoder = "libx264"
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 렌더링 실패:\n{proc.stderr[-3000:]}")

    # 배속(선택, 팝업에서 1.0~2.0): 자막까지 구워진 완성본에 후처리로 적용 — 자막도
    # 프레임과 함께 배속되므로 싱크 재계산이 필요 없다. 아웃트로/효과음보다 먼저.
    playback_speed = min(2.0, max(1.0, float(getattr(clip, "playback_speed", 1.0) or 1.0)))
    if abs(playback_speed - 1.0) >= 0.01:
        try:
            _apply_speed(output_path, playback_speed, used_encoder, source_fps)
        except Exception:  # noqa: BLE001 - 배속 실패 시 원속 결과물 유지(로그만)
            traceback.print_exc()
            playback_speed = 1.0

    # 콜드 오픈 티저(나열형 교훈 컷, 2026-10-04): 본편 속 펀치 대사를 맨 앞에 한 번 더 붙인다.
    teaser_dur = 0.0
    if not render_cfg.get("_teaser_pass"):
        try:
            teaser_dur = _prepend_teaser(video_path, segments, clip, output_path, render_cfg, captions_cfg, used_encoder)
        except Exception:  # noqa: BLE001 - 티저 실패 시 본편만 유지(로그만)
            traceback.print_exc()
            teaser_dur = 0.0

    # 효과음(선택): 본편 완성 후·아웃트로 이전에 whoosh를 합성해 믹싱한다. 도입부(0초)에
    # 하나, 무음 제거로 생긴 컷 경계마다 하나(전환음). 배속 구간이 있으면 컷 시각이 어긋날
    # 수 있어 컷 전환음은 배속이 없을 때만 넣는다. 실패해도 본 렌더는 유지(로그만).
    sfx_cfg = render_cfg.get("sfx") or {}
    if sfx_cfg.get("enabled"):
        sfx_times = [0.0] + ([round(teaser_dur, 2)] if teaser_dur > 0 else [])
        if sfx_cfg.get("whoosh_at_cuts", True) and keep_segments and len(keep_segments) > 1 and not warp_active:
            acc = 0.0
            for s, e in keep_segments[:-1]:
                acc += (e - s)
                sfx_times.append(round(teaser_dur + acc / playback_speed, 2))  # 배속 후 시간축 보정
        try:
            _add_sfx(output_path, sfx_times, sfx_cfg)
        except Exception:  # noqa: BLE001 - 효과음 실패는 치명적이지 않음
            traceback.print_exc()

    # 배경 음악(선택, 스튜디오 A2 트랙에서 업로드): 효과음 믹싱 다음·아웃트로 이전.
    bgm = getattr(clip, "bgm", None)
    if bgm and not bgm.get("muted") and bgm.get("filename"):
        bgm_path = video_path.parent / "bgm" / bgm["filename"]
        if bgm_path.exists():
            try:
                _mix_bgm(output_path, bgm_path, float(bgm.get("volume", 0.25) or 0.25), float(bgm.get("offset", 0.0) or 0.0))
            except Exception:  # noqa: BLE001 - 배경 음악 실패는 치명적이지 않음
                traceback.print_exc()

    # 끝에 로고 이미지 아웃트로(사용자 요청, 2026-09-03). 본 클립은 이미 output_path에
    # 완성됐으므로, 아웃트로 붙이기가 실패해도 렌더 전체를 실패시키지 않고 로그만 남긴다.
    outro_cfg = render_cfg.get("outro") or {}
    if outro_cfg.get("enabled"):
        image_path = Path(outro_cfg.get("image_path", ""))
        outro_dur = float(outro_cfg.get("duration_sec", 3) or 0)
        if image_path.exists() and outro_dur > 0:
            try:
                # 방금 렌더된 결과물의 실제 오디오 파라미터에 정확히 맞춘다(-c copy concat 필수 조건).
                sample_rate, channels = _probe_audio_params(output_path)
                _snd = Path(outro_cfg.get("sound_path") or "")
                outro_seg = _get_or_create_outro_segment(
                    image_path, outro_dur, resolution, source_fps, used_encoder,
                    sample_rate, channels,
                    sound_path=_snd if outro_cfg.get("sound_path") and _snd.exists() else None,
                    sound_volume=float(outro_cfg.get("sound_volume", 0.8) or 0.8),
                )
                _append_outro(output_path, outro_seg)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    # 모든 후처리가 끝난 뒤에만 최종 경로로 옮긴다(원자적). 여기까지 못 오면 이전에 잘
    # 나왔던 final_output_path는 손대지 않은 채 그대로 남는다.
    # Windows에서는 브라우저/플레이어가 이전 결과물을 열어두고 있으면 교체가 WinError 32로
    # 실패한다(다시 만들기 중에 미리보기를 켜둔 상황). 잠깐 기다렸다 몇 번 더 시도한다.
    _replace_with_retry(output_path, final_output_path)
    _replace_with_retry(ass_path, final_output_path.with_suffix(".ass"))

