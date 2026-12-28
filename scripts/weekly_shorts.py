"""매주 월요일 자동 실행: 교회 채널에 새로 올라온 설교를 쇼츠로 만들어 폴더에 모아 둔다.

사용자 요청(2026-12-29): "이제부터 올라가는 설교 매번 쇼츠로 만들어. 매주 월요일에 자동으로. 뽑아서 폴더에 잘 저장해놔."

흐름:
  1) 채널 '동영상' 탭에서 제목에 '설교'가 들어간 영상을 찾는다(이 채널은 주일 설교만 잘라
     "12월 27일 주일예배 설교(돌아서야 할 때)"처럼 올린다. 전체 예배 실황은 '라이브' 탭이라 안 섞인다).
  2) 아직 처리 안 한 것만: 분석(src.main.analyze) → 점수 상위 TOP_N개 렌더(render_selected).
  3) 완성본을 output/_weekly/<설교 날짜> <설교 제목>/ 에 "01 클립 제목.mp4"로 복사하고 목록.txt를 쓴다.
     원본 프로젝트(output/<영상 id>/)는 그대로 남아 편집기 '이전 프로젝트'에서 열어 고칠 수 있다.

상태 파일 weekly_state.json: 처음 실행 때는 지금 채널에 있는 설교를 전부 '본 것'으로 적고 가장 최근 1편만
처리한다(과거 설교 수십 편을 한꺼번에 굽지 않게). 실패한 설교는 다음 실행 때 다시 시도한다(MAX_ATTEMPTS까지).

실행: venv\\Scripts\\python.exe -m scripts.weekly_shorts   (작업 스케줄러는 weekly.bat을 부른다)
옵션: --dry-run(무엇을 만들지 보기만) / --video <id>(그 영상만 강제로) / --top N
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "weekly_state.json"
WEEKLY_ROOT = ROOT / "output" / "_weekly"
LOG_PATH = WEEKLY_ROOT / "weekly.log"
TOP_N = 5            # 설교 한 편에서 구워 둘 쇼츠 수(점수 순). 나머지 후보는 편집기에서 골라 만들 수 있다.
SCAN_LIMIT = 15      # 채널 목록에서 최근 몇 개까지 볼지
MAX_ATTEMPTS = 3     # 같은 설교를 몇 번까지 다시 시도할지
MAX_PER_RUN = 2      # 한 번 실행에 처리할 설교 수(성탄절처럼 한 주에 두 편 올라오는 주)


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        WEEKLY_ROOT.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_state() -> dict:
    try:
        d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("seen", [])
            d.setdefault("done", {})
            d.setdefault("attempts", {})
            return d
    except (OSError, ValueError):
        pass
    return {}


def save_state(state: dict) -> None:
    from src.fsutil import atomic_write_text
    atomic_write_text(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2))


def is_sermon(title: str) -> bool:
    return "설교" in title and "사본" not in title


def list_sermons(channel_url: str) -> list[dict]:
    """채널 '동영상' 탭의 설교(최신순)."""
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                           "skip_download": True, "playlistend": SCAN_LIMIT}) as ydl:
        info = ydl.extract_info(channel_url.rstrip("/") + "/videos", download=False) or {}
    return [{"id": e["id"], "title": e.get("title") or ""}
            for e in info.get("entries") or [] if e and e.get("id") and is_sermon(e.get("title") or "")]


def _safe_name(text: str, limit: int = 60) -> str:
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", text or "")
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t[:limit].rstrip(" .") or "제목없음"


def folder_name(sermon_title: str, now: datetime) -> str:
    """'12월 27일 주일예배 설교(돌아서야 할 때)' → '2026-12-27 돌아서야 할 때'."""
    m = re.search(r"(\d{1,2})월\s*(\d{1,2})일", sermon_title)
    date = ""
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = now.year - 1 if month > now.month + 1 else now.year   # 1월에 12월 설교를 처리하는 경우
        date = f"{year:04d}-{month:02d}-{day:02d}"
    name = re.search(r"\(([^)]+)\)\s*$", sermon_title.strip())
    label = name.group(1).strip() if name else sermon_title
    return _safe_name(f"{date} {label}".strip())


def _video_seconds(path: Path, fallback: float) -> float:
    """완성본의 실제 길이. 원본 구간 길이(clip.end-start)는 점프컷·배속 전이라 실제보다 길다(85초 구간 → 51초 영상)."""
    import subprocess
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return fallback


def process(video: dict, top_n: int) -> Path:
    from src.main import analyze, render_selected
    from src.projects import write_meta

    url = f"https://www.youtube.com/watch?v={video['id']}"
    log(f"분석 시작: {video['title']} ({url})")
    last = {"msg": ""}

    def progress(message, pct=None, eta_seconds=None):
        head = str(message).split(":")[0][:40]
        if head != last["msg"]:
            last["msg"] = head
            log(f"  {message}")

    video_dir, clips = analyze(url, progress=progress)
    write_meta(video_dir, title=video["title"], url=url, source="weekly")
    if not clips:
        raise RuntimeError("쇼츠 후보가 하나도 나오지 않았어요")
    picked = list(range(min(top_n, len(clips))))   # clips는 점수 순으로 정렬돼 온다
    log(f"후보 {len(clips)}개 중 상위 {len(picked)}개 렌더 시작")
    outputs = render_selected(video_dir, picked, progress=progress)

    dest = WEEKLY_ROOT / folder_name(video["title"], datetime.now())
    dest.mkdir(parents=True, exist_ok=True)
    from src.highlights import load_clips_json
    fresh = load_clips_json(video_dir / "clips.json")
    lines = [video["title"], url, f"만든 날: {datetime.now():%Y-%m-%d %H:%M}", ""]
    for n, (idx, src) in enumerate(zip(picked, outputs), 1):
        clip = fresh[idx] if idx < len(fresh) else clips[idx]
        title = " ".join((clip.title or "").split())
        target = dest / f"{n:02d} {_safe_name(title, 50)}.mp4"
        shutil.copy2(src, target)
        tags = " ".join(getattr(clip, "hashtags", None) or []) if not isinstance(getattr(clip, "hashtags", ""), str) \
            else clip.hashtags
        lines += [f"{n:02d}. {title}", f"    파일: {target.name}",
                  f"    길이 {_video_seconds(target, clip.end - clip.start):.0f}초 · 예측 점수 {clip.score:.0f}",
                  f"    해시태그: {tags}", ""]
    (dest / "목록.txt").write_text("\n".join(lines), encoding="utf-8")
    log(f"완료: {len(outputs)}개 → {dest}")
    return dest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--video", default="")
    ap.add_argument("--top", type=int, default=TOP_N)
    args = ap.parse_args()

    import os
    os.chdir(ROOT)   # 파이프라인이 output/·config.yaml을 상대 경로로 쓴다
    sys.path.insert(0, str(ROOT))
    from src.channel_tracking import channel_url_from_config

    channel = channel_url_from_config()
    if not channel:
        log("config.yaml church.youtube_channel이 비어 있어 중단")
        return 1
    try:
        sermons = list_sermons(channel)
    except Exception as e:  # noqa: BLE001
        log(f"채널 목록을 읽지 못했어요: {str(e)[:200]}")
        return 1
    if not sermons:
        log("채널에서 설교 영상을 찾지 못했어요")
        return 1

    state = load_state()
    if not state:
        # 첫 실행: 지금 있는 설교는 전부 '본 것'. 가장 최근 1편만 이번에 만든다.
        state = {"seen": [s["id"] for s in sermons[1:]], "done": {}, "attempts": {}}
        log(f"첫 실행 — 기존 설교 {len(state['seen'])}편은 건너뛰고 최신 1편부터 시작")
        if not args.dry_run:
            save_state(state)

    if args.video:
        todo = [s for s in sermons if s["id"] == args.video] or [{"id": args.video, "title": args.video}]
    else:
        todo = [s for s in sermons
                if s["id"] not in state["seen"] and s["id"] not in state["done"]
                and state["attempts"].get(s["id"], 0) < MAX_ATTEMPTS]
        todo = list(reversed(todo))[:MAX_PER_RUN]   # 오래된 것부터
    if not todo:
        log("새로 올라온 설교가 없어요")
        return 0
    for s in todo:
        log(f"대상: {s['title']} [{s['id']}]")
    if args.dry_run:
        return 0

    failed = 0
    for s in todo:
        state["attempts"][s["id"]] = state["attempts"].get(s["id"], 0) + 1
        save_state(state)
        try:
            dest = process(s, args.top)
            state["done"][s["id"]] = {"title": s["title"], "folder": str(dest),
                                      "at": datetime.now().isoformat(timespec="seconds")}
            save_state(state)
        except Exception as e:  # noqa: BLE001 - 한 편이 실패해도 다음 편은 계속
            failed += 1
            log(f"실패({state['attempts'][s['id']]}/{MAX_ATTEMPTS}): {s['title']} — {str(e)[:300]}")
            with LOG_PATH.open("a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
