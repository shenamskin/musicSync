"""Поиск и скачивание трека с YouTube (yt-dlp) для публикации в канал."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import httpx
import yt_dlp

from . import textmatch as tm

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "noprogress": True,
    # YouTube требует JS-рантайм: берём node или deno, что найдётся
    "js_runtimes": {k: {} for k in ("deno", "node", "bun") if shutil.which(k)} or {"deno": {}},
}
YT_URL = re.compile(r"(?:youtube\.com/(?:watch\?v=|shorts/|live/)|youtu\.be/|music\.youtube\.com/watch\?v=)([\w-]{11})")


def parse_url(text: str) -> str | None:
    m = YT_URL.search(text or "")
    return f"https://www.youtube.com/watch?v={m.group(1)}" if m else None


def score_video(artists: list[str], title: str, dur_s: int | None, v_title: str, channel: str,
                v_dur: int | None) -> float:
    vt = tm.norm(v_title)
    ch = tm.norm(re.sub(r"\s*-\s*topic$", "", channel or "", flags=re.I))
    t_score = max(tm.partial(tm.core(title), vt), tm.partial(tm.norm(title), vt))
    a_score = 0.0
    for a in artists[:2]:
        na = tm.norm(a)
        a_score = max(a_score, tm.partial(na, vt), tm.sim(na, ch))
    s = 0.55 * t_score + 0.3 * a_score
    if dur_s and v_dur:
        d = abs(dur_s - v_dur)
        s += 0.15 if d <= 3 else 0.1 if d <= 7 else 0.0 if d <= 15 else -0.15 if d <= 40 else -0.4
    if (channel or "").lower().endswith("- topic"):
        s += 0.1  # официальные «Topic»-каналы с аудио из релиза
    low_v, low_t = f" {vt} ", f" {tm.norm(title)} "
    if any(f" {w} " in low_v and f" {w} " not in low_t for w in tm.YT_BAD_WORDS):
        s -= 0.3
    return round(max(0.0, min(1.0, s)), 3)


def search(artists: list[str], title: str, dur_s: int | None, n: int = 8) -> list[dict]:
    query = f"{', '.join(artists[:2])} - {title}"
    opts = {**BASE_OPTS, "skip_download": True, "extract_flat": "in_playlist"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        cand = {
            "url": f"https://www.youtube.com/watch?v={e['id']}",
            "title": e.get("title") or "",
            "channel": e.get("channel") or e.get("uploader") or "",
            "duration": int(e["duration"]) if e.get("duration") else None,
        }
        cand["score"] = score_video(artists, title, dur_s, cand["title"], cand["channel"], cand["duration"])
        out.append(cand)
    out.sort(key=lambda c: c["score"], reverse=True)
    return out


def video_info(url: str) -> dict:
    with yt_dlp.YoutubeDL({**BASE_OPTS, "skip_download": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    return {"url": url, "title": info.get("title") or "", "channel": info.get("channel") or "",
            "duration": int(info["duration"]) if info.get("duration") else None}


def download_mp3(url: str, out_dir: Path, bitrate: str = "192") -> tuple[Path, int | None]:
    opts = {
        **BASE_OPTS,
        "format": "bestaudio/best",
        "outtmpl": str(out_dir / "%(id)s.%(ext)s"),
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": bitrate}],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    path = out_dir / f"{info['id']}.mp3"
    if not path.exists():
        raise RuntimeError("yt-dlp не создал mp3 (установлен ли ffmpeg?)")
    return path, int(info["duration"]) if info.get("duration") else None


def fetch_cover(url: str | None, dest: Path) -> Path | None:
    if not url:
        return None
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        r.raise_for_status()
        dest.write_bytes(r.content)
        return dest
    except httpx.HTTPError:
        return None


def tag_mp3(src: Path, dest: Path, *, title: str, artist: str, album: str | None, cover: Path | None) -> Path:
    """Прописать ID3-теги и обложку, чтобы у скачанного из канала файла были нормальные метаданные."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-disposition:v", "attached_pic",
                "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    else:
        cmd += ["-map", "0:a"]
    cmd += ["-c", "copy", "-id3v2_version", "3", "-map_metadata", "-1",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}"]
    if album:
        cmd += ["-metadata", f"album={album}"]
    cmd.append(str(dest))
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        return dest
    except (subprocess.SubprocessError, OSError):
        return src
