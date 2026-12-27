"""Загрузка config.toml."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.toml"


class ConfigError(Exception):
    pass


def parse_playlist_id(value: str) -> str:
    value = value.strip()
    m = re.search(r"playlist[/:]([A-Za-z0-9]{22})", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{22}", value):
        return value
    raise ConfigError(f"Не понимаю ID плейлиста Spotify: {value!r}")


@dataclass
class Config:
    path: Path
    data_dir: Path
    # telegram (аккаунт пользователя)
    tg_api_id: int
    tg_api_hash: str
    tg_channel: str
    # spotify
    sp_client_id: str
    sp_redirect_uri: str
    sp_playlist_id: str
    # бот для уведомлений и разбора
    bot_token: str
    bot_chat_id: int | None
    # синхронизация
    tg_to_sp: bool
    sp_to_tg: bool
    max_uploads_per_run: int
    spotify_added_after: str
    notify_when_nothing: bool
    # сопоставление
    auto_threshold: float
    review_threshold: float
    # youtube
    yt_auto_threshold: float
    yt_max_duration_diff: int
    audio_quality: str
    caption_template: str
    # shazam
    shazam_enabled: bool
    shazam_max_per_run: int

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def cache_dir(self) -> Path:
        d = self.data_dir / "cache"
        d.mkdir(parents=True, exist_ok=True)
        return d


def load(path: Path | None = None) -> Config:
    path = Path(path or DEFAULT_CONFIG)
    if not path.exists():
        raise ConfigError(
            f"Нет файла {path}. Скопируйте config.example.toml в config.toml и заполните его."
        )
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    def sec(name: str) -> dict:
        return raw.get(name, {}) or {}

    tg, sp, bot, sync, match, yt, sh = (
        sec("telegram"), sec("spotify"), sec("bot"), sec("sync"),
        sec("matching"), sec("youtube"), sec("shazam"),
    )

    def need(d: dict, key: str, section: str):
        v = d.get(key)
        if v in (None, "", 0):
            raise ConfigError(f"В config.toml не заполнено [{section}] {key}")
        return v

    data_dir = Path(raw.get("data_dir") or ROOT / "data")
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)

    chat_id = bot.get("chat_id")
    return Config(
        path=path,
        data_dir=data_dir,
        tg_api_id=int(need(tg, "api_id", "telegram")),
        tg_api_hash=str(need(tg, "api_hash", "telegram")),
        tg_channel=str(need(tg, "channel", "telegram")),
        sp_client_id=str(need(sp, "client_id", "spotify")),
        sp_redirect_uri=str(sp.get("redirect_uri") or "http://127.0.0.1:8888/callback"),
        sp_playlist_id=parse_playlist_id(str(need(sp, "playlist", "spotify"))),
        bot_token=str(need(bot, "token", "bot")),
        bot_chat_id=int(chat_id) if chat_id else None,
        tg_to_sp=bool(sync.get("telegram_to_spotify", True)),
        sp_to_tg=bool(sync.get("spotify_to_telegram", True)),
        max_uploads_per_run=int(sync.get("max_uploads_per_run", 15)),
        spotify_added_after=str(sync.get("spotify_added_after", "") or ""),
        notify_when_nothing=bool(sync.get("notify_when_nothing", False)),
        auto_threshold=float(match.get("auto_threshold", 0.85)),
        review_threshold=float(match.get("review_threshold", 0.55)),
        yt_auto_threshold=float(yt.get("auto_threshold", 0.80)),
        yt_max_duration_diff=int(yt.get("max_duration_diff", 7)),
        audio_quality=str(yt.get("mp3_bitrate", "192")),
        caption_template=str(yt.get("caption", "")),
        shazam_enabled=bool(sh.get("enabled", True)),
        shazam_max_per_run=int(sh.get("max_per_run", 40)),
    )
