"""이전 프로젝트 목록: output/<영상>/ 폴더 하나가 프로젝트 하나다.

왜 필요한가(2026-12-29 사용자 요청: "기존에 했던 것들도 잘 저장되어 있게, 이전 프로젝트라고 해서"):
  분석·편집 결과는 output/<id>/에 계속 남아 있었지만 편집기 첫 화면에는 링크 입력 칸뿐이라, 예전 작업을
  다시 열려면 같은 유튜브 링크를 기억해 다시 넣어야 했다. 이 모듈이 폴더들을 훑어 목록을 만든다.

project.json(폴더마다 하나, 없어도 됨): {"title": 원본 영상 제목, "url": 원본 링크, "source": "weekly"|…}
  예전 폴더에는 없으므로 backfill_titles()가 교회 채널 목록에서 제목을 찾아 채운다.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from src.fsutil import atomic_write_text

OUTPUT_ROOT = Path("output")
META_NAME = "project.json"


def read_meta(video_dir: Path) -> dict:
    try:
        d = json.loads((video_dir / META_NAME).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_meta(video_dir: Path, **fields) -> None:
    meta = read_meta(video_dir)
    meta.update({k: v for k, v in fields.items() if v not in (None, "")})
    atomic_write_text(video_dir / META_NAME, json.dumps(meta, ensure_ascii=False, indent=2))


def list_projects(output_root: Path = OUTPUT_ROOT) -> list[dict]:
    """최근에 손댄 순서. clips.json이 있는 폴더만(분석이 끝난 프로젝트)."""
    rows = []
    for clips_path in output_root.glob("*/clips.json"):
        video_dir = clips_path.parent
        if video_dir.name.startswith("_"):
            continue
        try:
            clips = json.loads(clips_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(clips, list) or not clips:
            continue
        meta = read_meta(video_dir)
        first = clips[0] if isinstance(clips[0], dict) else {}
        praise = first.get("clip_type") == "praise"
        title = meta.get("title") or " ".join(str(first.get("title") or "").split()) or video_dir.name
        rendered = len(list((video_dir / "clips").glob("short_*.mp4"))) if (video_dir / "clips").is_dir() else 0
        mtime = clips_path.stat().st_mtime
        rows.append({
            "id": video_dir.name,
            "title": title,
            "kind": "찬양" if praise else "말씀",
            "clips": len(clips),
            "rendered": rendered,
            "date": datetime.fromtimestamp(mtime).strftime("%Y.%m.%d"),
            "mtime": mtime,
            "weekly": meta.get("source") == "weekly",
        })
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


def backfill_titles(channel_url: str, output_root: Path = OUTPUT_ROOT, limit: int = 200) -> int:
    """project.json이 없는 유튜브 프로젝트에 교회 채널 목록(동영상·라이브 탭)의 제목을 채운다. 반환: 채운 수."""
    import yt_dlp
    titles: dict[str, str] = {}
    for tab in ("videos", "streams"):
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                                   "skip_download": True, "playlistend": limit}) as ydl:
                info = ydl.extract_info(f"{channel_url.rstrip('/')}/{tab}", download=False) or {}
        except Exception as e:  # noqa: BLE001 - 제목은 덤, 못 읽어도 목록은 클립 제목으로 나온다
            print(f"[projects] {tab} 탭 읽기 실패: {str(e)[:120]}", flush=True)
            continue
        for e in info.get("entries") or []:
            if e and e.get("id") and e.get("title"):
                titles[e["id"]] = e["title"]
    n = 0
    for clips_path in output_root.glob("*/clips.json"):
        video_dir = clips_path.parent
        if video_dir.name in titles and not read_meta(video_dir).get("title"):
            write_meta(video_dir, title=titles[video_dir.name],
                       url=f"https://www.youtube.com/watch?v={video_dir.name}")
            n += 1
    return n


if __name__ == "__main__":
    from src.channel_tracking import channel_url_from_config
    print(f"[projects] 제목 채움: {backfill_titles(channel_url_from_config())}개")
    for r in list_projects()[:60]:
        print(f"  {r['date']} {r['kind']} 클립 {r['clips']}·완성 {r['rendered']} | {r['title'][:50]}")
