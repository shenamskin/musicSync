"""Работа с каналом от имени аккаунта пользователя (Telethon)."""
from __future__ import annotations

import re
from pathlib import Path

from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeAudio

from .config import Config

AUDIO_NAME = re.compile(r"\.(mp3|m4a|flac|ogg|opus|wav|aac|wma|aiff?)$", re.I)


def parse_channel(value: str):
    v = value.strip()
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    m = re.search(r"t\.me/(?:s/)?([A-Za-z0-9_]{4,})/?$", v)
    if m and not v.rstrip("/").endswith(("joinchat", "+")):
        return m.group(1)
    return v.lstrip("@") if not v.startswith("http") else v


class TG:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.client = TelegramClient(str(cfg.data_dir / "telegram"), cfg.tg_api_id, cfg.tg_api_hash)
        self.entity = None

    async def __aenter__(self) -> "TG":
        await self.client.connect()
        if not await self.client.is_user_authorized():
            await self.client.disconnect()
            raise RuntimeError("Нет входа в Telegram. Запустите: musicsync setup")
        await self.resolve_channel()
        return self

    async def __aexit__(self, *exc):
        await self.client.disconnect()

    async def login_interactive(self) -> None:
        await self.client.start()  # спросит телефон, код и пароль 2FA в терминале
        await self.resolve_channel()

    async def resolve_channel(self):
        target = parse_channel(self.cfg.tg_channel)
        try:
            self.entity = await self.client.get_entity(target)
        except ValueError:
            # приватный канал по числовому ID: нужно, чтобы он попал в кэш диалогов
            await self.client.get_dialogs()
            self.entity = await self.client.get_entity(target)
        return self.entity

    def link_prefix(self) -> str:
        e = self.entity
        if getattr(e, "username", None):
            return f"https://t.me/{e.username}/"
        return f"https://t.me/c/{e.id}/"

    async def iter_audio(self, min_id: int = 0):
        """Посты канала с аудио, от старых к новым. Отдаёт словари."""
        async for msg in self.client.iter_messages(self.entity, min_id=min_id, reverse=True):
            f = msg.file
            if not f or msg.voice or msg.video or msg.video_note:
                continue
            is_audio = bool(msg.audio) or (f.mime_type or "").startswith("audio/") or AUDIO_NAME.search(f.name or "")
            if not is_audio:
                continue
            yield {
                "msg_id": msg.id,
                "performer": f.performer,
                "title": f.title,
                "file_name": f.name,
                "caption": msg.message or None,
                "duration": int(f.duration) if f.duration else None,
                "posted_at": msg.date.isoformat() if msg.date else None,
            }

    async def download(self, msg_id: int, dest: Path) -> Path | None:
        msg = await self.client.get_messages(self.entity, ids=msg_id)
        if not msg or not msg.file:
            return None
        path = await self.client.download_media(msg, file=str(dest))
        return Path(path) if path else None

    async def send_audio(self, path: Path, *, title: str, performer: str, duration: int | None,
                         thumb: Path | None, caption: str) -> int:
        msg = await self.client.send_file(
            self.entity, str(path), caption=caption or None, parse_mode="html",
            thumb=str(thumb) if thumb else None,
            attributes=[DocumentAttributeAudio(duration=int(duration or 0), title=title, performer=performer)],
        )
        return msg.id
