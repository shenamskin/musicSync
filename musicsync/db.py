"""Состояние синхронизации в SQLite."""
from __future__ import annotations

import fcntl
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_tracks (
    msg_id      INTEGER PRIMARY KEY,
    performer   TEXT,
    title       TEXT,
    file_name   TEXT,
    caption     TEXT,
    duration    INTEGER,
    origin      TEXT NOT NULL DEFAULT 'channel',  -- channel | spotify (залит программой)
    status      TEXT NOT NULL DEFAULT 'new',      -- new | review | approved | synced | ignored
    spotify_uri TEXT,
    score       REAL,
    reason      TEXT,
    candidates  TEXT,                             -- JSON: варианты из Spotify
    shazam      TEXT,                             -- JSON: результат распознавания
    notified    INTEGER NOT NULL DEFAULT 0,
    posted_at   TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS tg_status ON tg_tracks(status);
CREATE INDEX IF NOT EXISTS tg_uri ON tg_tracks(spotify_uri);

CREATE TABLE IF NOT EXISTS sp_tracks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    uri         TEXT NOT NULL UNIQUE,
    name        TEXT,
    artists     TEXT,                             -- JSON-список имён
    album       TEXT,
    duration_ms INTEGER,
    isrc        TEXT,
    image_url   TEXT,
    url         TEXT,
    added_at    TEXT,
    in_playlist INTEGER NOT NULL DEFAULT 1,
    origin      TEXT NOT NULL DEFAULT 'playlist', -- playlist | telegram (добавлен программой)
    status      TEXT NOT NULL DEFAULT 'new',      -- new | review | approved | synced | ignored
    tg_msg_id   INTEGER,
    yt_url      TEXT,
    score       REAL,
    reason      TEXT,
    candidates  TEXT,                             -- JSON: варианты с YouTube
    dup_msg_id  INTEGER,                          -- похожий пост, который уже есть в канале
    notified    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS sp_status ON sp_tracks(status);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    # --- общее ---
    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def x(self, sql: str, *args) -> sqlite3.Cursor:
        return self.conn.execute(sql, args)

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        r = self.one("SELECT value FROM meta WHERE key=?", key)
        return r["value"] if r else default

    def set_meta(self, key: str, value) -> None:
        self.x("INSERT INTO meta(key, value) VALUES(?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))

    # --- telegram ---
    def update_tg(self, msg_id: int, **fields) -> None:
        fields["updated_at"] = now()
        for k in ("candidates", "shazam"):
            if k in fields and not isinstance(fields[k], (str, type(None))):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE tg_tracks SET {cols} WHERE msg_id=?", *fields.values(), msg_id)

    def insert_tg(self, **fields) -> None:
        fields.setdefault("updated_at", now())
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        self.x(f"INSERT OR IGNORE INTO tg_tracks({cols}) VALUES({marks})", *fields.values())

    # --- spotify ---
    def update_sp(self, sp_id: int, **fields) -> None:
        fields["updated_at"] = now()
        for k in ("candidates", "artists"):
            if k in fields and not isinstance(fields[k], (str, type(None))):
                fields[k] = json.dumps(fields[k], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE sp_tracks SET {cols} WHERE id=?", *fields.values(), sp_id)

    def upsert_sp_track(self, t: dict, **extra) -> int:
        """Вставить трек плейлиста (или обновить его метаданные). Возвращает id."""
        row = self.one("SELECT id FROM sp_tracks WHERE uri=?", t["uri"])
        meta = dict(
            name=t["name"], artists=json.dumps(t["artists"], ensure_ascii=False),
            album=t.get("album"), duration_ms=t.get("duration_ms"), isrc=t.get("isrc"),
            image_url=t.get("image_url"), url=t.get("url"),
        )
        if row:
            self.update_sp(row["id"], **meta, **{k: v for k, v in extra.items() if k != "added_at"})
            return row["id"]
        fields = {"uri": t["uri"], **meta, "added_at": t.get("added_at"), **extra, "updated_at": now()}
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self.x(f"INSERT INTO sp_tracks({cols}) VALUES({marks})", *fields.values())
        return cur.lastrowid


def loads(value: str | None, default=None):
    if not value:
        return default
    try:
        return json.loads(value)
    except ValueError:
        return default


class LockBusy(Exception):
    pass


@contextmanager
def sync_lock(data_dir: Path, wait: bool = True):
    """Чтобы синхронизация по расписанию, бот и ручной запуск не работали одновременно."""
    path = Path(data_dir) / "sync.lock"
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise LockBusy() from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
