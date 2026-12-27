"""Распознавание трека по звуку (shazamio), для файлов без нормальных тегов."""
from __future__ import annotations

from pathlib import Path


def available() -> bool:
    try:
        import shazamio  # noqa: F401
        return True
    except ImportError:
        return False


async def recognize(path: Path) -> dict | None:
    from shazamio import Shazam

    sh = Shazam()
    try:
        out = await sh.recognize(str(path))
    finally:
        try:
            await sh.close()
        except Exception:
            pass
    t = (out or {}).get("track")
    if not t:
        return None
    return {"artist": t.get("subtitle") or "", "title": t.get("title") or "", "isrc": t.get("isrc")}
