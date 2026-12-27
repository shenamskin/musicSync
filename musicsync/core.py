"""Ядро: синхронизация в обе стороны, очередь разбора и уведомления."""
from __future__ import annotations

import asyncio
import html
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import shazam as shz
from . import textmatch as tm
from . import youtube
from .botapi import Bot, BotError, esc
from .config import Config
from .db import DB, LockBusy, loads, now, sync_lock
from .spotify import Spotify, SpotifyError, parse_track_uri
from .tg import TG

Log = Callable[[str], None]


def make_spotify(cfg: Config) -> Spotify:
    return Spotify(cfg.sp_client_id, cfg.sp_redirect_uri, cfg.data_dir / "spotify_token.json")


def admin_chat(cfg: Config, db: DB) -> int | None:
    if cfg.bot_chat_id:
        return cfg.bot_chat_id
    v = db.get_meta("bot_chat_id")
    return int(v) if v else None


# ---------- подписи ----------
def artists_of(row) -> list[str]:
    return loads(row["artists"], []) or []


def sp_label(row) -> str:
    return f"{', '.join(artists_of(row))} — {row['name']}"


def tg_label(row) -> str:
    a, t, _ = tm.parse_tg(row["performer"], row["title"], row["file_name"], row["caption"])
    if t:
        return f"{a} — {t}" if a else t
    return row["file_name"] or f"пост #{row['msg_id']}"


def post_link(db: DB, msg_id: int | None) -> str | None:
    prefix = db.get_meta("channel_link_prefix")
    return f"{prefix}{msg_id}" if prefix and msg_id else None


def cand_label(c: dict) -> str:
    return f"{', '.join(c.get('artists') or [])} — {c.get('name')}"


def safe_filename(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s).strip()[:150] or "track.mp3"


def html_to_text(s: str) -> str:
    s = re.sub(r'<a href="([^"]*)">(.*?)</a>', r"\2 (\1)", s)
    return html.unescape(re.sub(r"<[^>]+>", "", s))


# ---------- связывание ----------
def link(db: DB, msg_id: int, sp_id: int, uri: str) -> None:
    db.update_tg(msg_id, status="synced", spotify_uri=uri, reason=None)
    db.update_sp(sp_id, status="synced", tg_msg_id=msg_id, reason=None, dup_msg_id=None)


def approve_tg(db: DB, msg_id: int, track: dict, score: float, reason: str = "") -> str:
    """Трек из канала сопоставлен с треком Spotify. Возвращает 'linked' или 'approved'."""
    row = db.one("SELECT id, in_playlist FROM sp_tracks WHERE uri=?", track["uri"])
    if row and row["in_playlist"]:
        link(db, msg_id, row["id"], track["uri"])
        return "linked"
    db.upsert_sp_track(track, in_playlist=0, origin="telegram", status="synced", tg_msg_id=msg_id)
    db.update_tg(msg_id, status="approved", spotify_uri=track["uri"], score=score, reason=reason or None)
    return "approved"


def review_count(db: DB) -> int:
    return (db.one("SELECT COUNT(*) c FROM tg_tracks WHERE status='review'")["c"]
            + db.one("SELECT COUNT(*) c FROM sp_tracks WHERE status='review' AND in_playlist=1")["c"])


@dataclass
class Report:
    dry_run: bool = False
    scanned_tg: int = 0
    scanned_sp: int = 0
    linked: int = 0
    added_to_spotify: list[str] = field(default_factory=list)
    posted: list[str] = field(default_factory=list)
    upload_backlog: int = 0
    errors: list[str] = field(default_factory=list)

    def changed(self) -> bool:
        return bool(self.linked or self.added_to_spotify or self.posted or self.errors)


class Syncer:
    def __init__(self, cfg: Config, db: DB, *, dry_run: bool = False, log: Log = print):
        self.cfg, self.db, self.dry, self.log = cfg, db, dry_run, log
        self.sp = make_spotify(cfg)
        self.tg: TG | None = None
        self.report = Report(dry_run=dry_run)
        self.shazam_left = cfg.shazam_max_per_run if cfg.shazam_enabled and shz.available() else 0

    # ======== полный проход ========
    async def run(self, tg_to_sp: bool | None = None, sp_to_tg: bool | None = None) -> Report:
        tg_to_sp = self.cfg.tg_to_sp if tg_to_sp is None else tg_to_sp
        sp_to_tg = self.cfg.sp_to_tg if sp_to_tg is None else sp_to_tg
        async with TG(self.cfg) as tg:
            self.tg = tg
            self.db.set_meta("channel_link_prefix", tg.link_prefix())
            self.db.set_meta("channel_title", getattr(tg.entity, "title", "") or "")
            await self.scan_channel()
            self.scan_playlist()
            self.link_by_uri()
            if tg_to_sp:
                await self.match_channel()
            if sp_to_tg:
                self.match_playlist()
            self.apply_tg_to_sp() if tg_to_sp else None
            if sp_to_tg:
                await self.apply_sp_to_tg()
        return self.report

    # ======== сбор данных ========
    async def scan_channel(self) -> None:
        last = int(self.db.get_meta("tg_last_msg_id", "0") or 0)
        self.log("Telegram: читаю канал" + (" целиком (первый запуск)…" if not last else " (новые посты)…"))
        n, top = 0, last
        async for m in self.tg.iter_audio(min_id=last):
            self.db.insert_tg(**m)
            n += 1
            top = max(top, m["msg_id"])
        self.db.set_meta("tg_last_msg_id", top)
        self.report.scanned_tg = n
        total = self.db.one("SELECT COUNT(*) c FROM tg_tracks")["c"]
        self.log(f"  новых аудио: {n}, всего в базе: {total}")

    def scan_playlist(self) -> None:
        self.log("Spotify: читаю плейлист…")
        tracks = self.sp.playlist_tracks(self.cfg.sp_playlist_id)
        uris = set()
        for t in tracks:
            uris.add(t["uri"])
            self.db.upsert_sp_track(t, in_playlist=1)
        for r in self.db.q("SELECT id, uri FROM sp_tracks WHERE in_playlist=1"):
            if r["uri"] not in uris:
                self.db.update_sp(r["id"], in_playlist=0)
        self.report.scanned_sp = len(tracks)
        self.log(f"  треков в плейлисте: {len(tracks)}")

    def link_by_uri(self) -> None:
        """Связать то, что уже совпадает по URI (например, добавлено вручную)."""
        for r in self.db.q("SELECT t.msg_id FROM tg_tracks t JOIN sp_tracks s ON s.uri=t.spotify_uri "
                           "WHERE t.status='approved' AND s.in_playlist=1"):
            self.db.update_tg(r["msg_id"], status="synced")
        for s in self.db.q("SELECT id, uri FROM sp_tracks WHERE in_playlist=1 AND status IN ('new','review','approved')"):
            t = self.db.one("SELECT msg_id FROM tg_tracks WHERE spotify_uri=? ORDER BY msg_id LIMIT 1", s["uri"])
            if t:
                link(self.db, t["msg_id"], s["id"], s["uri"])
                self.report.linked += 1

    # ======== Telegram → Spotify ========
    def _best_local(self, artist, title, dur, playlist) -> tuple[sqlite3.Row | None, float]:
        best, bs = None, 0.0
        if not title:
            return None, 0.0
        for p in playlist:
            s = tm.score(artist, title, dur, artists_of(p), p["name"], (p["duration_ms"] or 0) // 1000 or None)
            if s > bs:
                best, bs = p, s
        return best, bs

    def search_spotify(self, artist: str | None, title: str, dur: int | None) -> list[dict]:
        def strip(s: str) -> str:
            return s.replace('"', " ").strip()

        queries = []
        if artist:
            a1 = (tm.split_artists(artist) or [tm.norm(artist)])[0]
            queries.append(f'track:"{strip(tm.core(title) or tm.norm(title))}" artist:"{strip(a1)}"')
            queries.append(f"{tm.clean(artist)} {tm.clean(title)}")
        else:
            queries.append(tm.clean(title))
        found: dict[str, dict] = {}
        for q in queries:
            if not q.strip():
                continue
            for t in self.sp.search(q, 10):
                if t["uri"] in found or t.get("is_local"):
                    continue
                t["score"] = round(tm.score(artist, title, dur, t["artists"], t["name"],
                                            (t["duration_ms"] or 0) // 1000 or None), 3)
                found[t["uri"]] = t
            if found and max(c["score"] for c in found.values()) >= self.cfg.auto_threshold:
                break
        return sorted(found.values(), key=lambda c: c["score"], reverse=True)

    async def _shazam(self, msg_id: int) -> tuple[dict | None, bool]:
        """(результат, окончательно ли). Сетевые сбои не запоминаем, чтобы повторить позже."""
        tmp = Path(tempfile.mkdtemp(dir=self.cfg.cache_dir))
        try:
            path = await self.tg.download(msg_id, tmp)
            if not path:
                return None, True
            return await shz.recognize(path), True
        except Exception as e:  # noqa: BLE001
            self.log(f"  Shazam: ошибка ({e})")
            return None, False
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def match_channel(self) -> None:
        rows = self.db.q("SELECT * FROM tg_tracks WHERE status='new' ORDER BY msg_id")
        if not rows:
            return
        self.log(f"Сопоставляю {len(rows)} трек(ов) из канала со Spotify…")
        playlist = self.db.q("SELECT * FROM sp_tracks WHERE in_playlist=1")
        for i, r in enumerate(rows, 1):
            try:
                await self._match_one(r, playlist)
            except SpotifyError as e:
                self.report.errors.append(f"Spotify: {e}")
                self.log(f"  Spotify: {e}. Остальные треки обработаю в следующий раз.")
                return
            if i % 25 == 0:
                self.log(f"  …{i}/{len(rows)}")

    async def _match_one(self, r, playlist) -> None:
        cfg, db = self.cfg, self.db
        msg_id, dur = r["msg_id"], r["duration"]
        artist, title, src = tm.parse_tg(r["performer"], r["title"], r["file_name"], r["caption"])

        def done(track: dict, score: float, reason: str = "") -> None:
            if approve_tg(db, msg_id, track, score, reason) == "linked":
                self.report.linked += 1

        # 1) уже есть в плейлисте?
        best, bs = self._best_local(artist, title, dur, playlist)
        if best and bs >= cfg.auto_threshold:
            link(db, msg_id, best["id"], best["uri"])
            self.report.linked += 1
            return
        # 2) поиск в Spotify
        cands = self.search_spotify(artist, title, dur) if title else []
        if cands and cands[0]["score"] >= cfg.auto_threshold:
            done(cands[0], cands[0]["score"])
            return
        # 3) распознавание по звуку
        sh = loads(r["shazam"])
        if sh is None and self.shazam_left > 0:
            self.shazam_left -= 1
            self.log(f"  распознаю по звуку: {tg_label(r)}")
            res, final = await self._shazam(msg_id)
            if final:
                sh = res or {"none": True}
                db.update_tg(msg_id, shazam=sh)
        if sh and not sh.get("none") and sh.get("title"):
            sa, st = sh.get("artist"), sh["title"]
            local, ls = self._best_local(sa, st, dur, playlist)
            if local and ls >= cfg.auto_threshold:
                link(db, msg_id, local["id"], local["uri"])
                self.report.linked += 1
                return
            more = []
            if sh.get("isrc"):
                for t in self.sp.search(f"isrc:{sh['isrc']}", 3):
                    t["score"] = 0.97  # совпадение по ISRC — это тот же релиз
                    more.append(t)
            more += self.search_spotify(sa, st, dur)
            merged = {c["uri"]: c for c in cands}
            for c in more:
                if c["uri"] not in merged or merged[c["uri"]]["score"] < c["score"]:
                    merged[c["uri"]] = c
            cands = sorted(merged.values(), key=lambda c: c["score"], reverse=True)
            if cands and cands[0]["score"] >= cfg.auto_threshold:
                done(cands[0], cands[0]["score"], "распознан по звуку (Shazam)")
                return
        # 4) в очередь разбора
        top = cands[0]["score"] if cands else 0.0
        if not title and not (sh and sh.get("title")):
            reason = "нет названия и тегов" + (", по звуку не распознан" if sh else "")
        elif not cands:
            reason = "не найден в Spotify"
        elif top >= cfg.review_threshold:
            reason = f"неуверенное совпадение ({round(top * 100)}%)"
        else:
            reason = f"не найден в Spotify (лучший вариант — {round(top * 100)}%)"
        keep = ("uri", "id", "name", "artists", "album", "duration_ms", "isrc", "image_url", "url", "score")
        db.update_tg(msg_id, status="review", score=top, reason=reason, notified=0,
                     candidates=[{k: c.get(k) for k in keep} for c in cands[:5]])

    # ======== Spotify → Telegram ========
    def match_playlist(self) -> None:
        cfg, db = self.cfg, self.db
        rows = db.q("SELECT * FROM sp_tracks WHERE in_playlist=1 AND status='new' ORDER BY added_at, id")
        if not rows:
            return
        self.log(f"Ищу пары для {len(rows)} трек(ов) из Spotify…")
        tg_rows = []
        for r in db.q("SELECT * FROM tg_tracks"):
            a, t, _ = tm.parse_tg(r["performer"], r["title"], r["file_name"], r["caption"])
            tg_rows.append((r, a, t, loads(r["shazam"]) or {}))
        taken: set[int] = set()
        yt_errors = 0
        for i, s in enumerate(rows, 1):
            if cfg.spotify_added_after and (s["added_at"] or "") < cfg.spotify_added_after:
                db.update_sp(s["id"], status="ignored", reason=f"добавлен до {cfg.spotify_added_after}")
                continue
            arts, name = artists_of(s), s["name"]
            dur = (s["duration_ms"] or 0) // 1000 or None
            best, bs = None, 0.0
            for r, a, t, sh in tg_rows:
                if r["msg_id"] in taken or (r["spotify_uri"] and r["spotify_uri"] != s["uri"]):
                    continue
                sc = tm.score(a, t, r["duration"], arts, name, dur) if t else 0.0
                if sh.get("title"):
                    sc = max(sc, tm.score(sh.get("artist"), sh["title"], r["duration"], arts, name, dur))
                if sc > bs:
                    best, bs = r, sc
            if best and bs >= cfg.auto_threshold:
                link(db, best["msg_id"], s["id"], s["uri"])
                taken.add(best["msg_id"])
                self.report.linked += 1
                continue
            if s["uri"].startswith("spotify:local:") and not name:
                db.update_sp(s["id"], status="review", reason="локальный файл без названия", notified=0)
                continue
            try:
                cands = youtube.search(arts, name, dur)
            except Exception as e:  # noqa: BLE001
                yt_errors += 1
                self.log(f"  YouTube: ошибка поиска «{sp_label(s)}»: {e}")
                if yt_errors >= 3:
                    self.report.errors.append(f"YouTube недоступен: {e}")
                    return
                continue
            top = cands[0] if cands else None
            dup = best if best and bs >= cfg.review_threshold else None
            good_dur = bool(top and top["duration"] and dur and abs(top["duration"] - dur) <= cfg.yt_max_duration_diff)
            if top and top["score"] >= cfg.yt_auto_threshold and good_dur and not dup:
                db.update_sp(s["id"], status="approved", yt_url=top["url"], score=top["score"],
                             candidates=cands[:5], reason=None)
            else:
                if dup:
                    reason = f"возможно, уже есть в канале ({round(bs * 100)}%)"
                elif not top:
                    reason = "не найден на YouTube"
                else:
                    reason = f"сомнительное совпадение на YouTube ({round(top['score'] * 100)}%)"
                    if top["duration"] and dur and not good_dur:
                        reason += f", длительность {tm.fmt_duration(top['duration'])} вместо {tm.fmt_duration(dur)}"
                db.update_sp(s["id"], status="review", candidates=cands[:5], score=top["score"] if top else 0,
                             reason=reason, dup_msg_id=dup["msg_id"] if dup else None, notified=0)
            if i % 20 == 0:
                self.log(f"  …{i}/{len(rows)}")

    # ======== применение решений ========
    def apply_tg_to_sp(self) -> None:
        rows = self.db.q("SELECT * FROM tg_tracks WHERE status='approved' ORDER BY msg_id")
        if not rows:
            return
        in_pl = {r["uri"] for r in self.db.q("SELECT uri FROM sp_tracks WHERE in_playlist=1")}
        to_add: list[str] = []
        for r in rows:
            if r["spotify_uri"] not in in_pl and r["spotify_uri"] not in to_add:
                to_add.append(r["spotify_uri"])
        if to_add:
            self.log(("[пробный запуск] " if self.dry else "") + f"Добавляю в Spotify: {len(to_add)}")
            if not self.dry:
                self.sp.add_tracks(self.cfg.sp_playlist_id, to_add)
        for r in rows:
            self.db.update_tg(r["msg_id"], status="synced")
        for uri in to_add:
            sp = self.db.one("SELECT * FROM sp_tracks WHERE uri=?", uri)
            if sp:
                self.db.update_sp(sp["id"], in_playlist=1, added_at=now())
                self.report.added_to_spotify.append(sp_label(sp))

    async def apply_sp_to_tg(self) -> None:
        limit = self.cfg.max_uploads_per_run
        rows = self.db.q("SELECT * FROM sp_tracks WHERE status='approved' AND in_playlist=1 "
                         "AND yt_url IS NOT NULL ORDER BY added_at, id LIMIT ?", limit)
        for s in rows:
            label = sp_label(s)
            if self.dry:
                self.report.posted.append(label)
                self.db.update_sp(s["id"], status="synced")
                continue
            self.log(f"Публикую в канал: {label}")
            try:
                msg_id = await self._upload(s)
            except Exception as e:  # noqa: BLE001
                msg = str(e).splitlines()[0][:200] if str(e) else type(e).__name__
                self.db.update_sp(s["id"], status="review", reason=f"не удалось скачать/залить: {msg}", notified=0)
                self.log(f"  ошибка: {msg}")
                continue
            arts = artists_of(s)
            self.db.insert_tg(msg_id=msg_id, performer=", ".join(arts), title=s["name"],
                              file_name=safe_filename(f"{', '.join(arts)} - {s['name']}.mp3"),
                              duration=(s["duration_ms"] or 0) // 1000 or None, origin="spotify",
                              status="synced", spotify_uri=s["uri"], posted_at=now())
            self.db.update_sp(s["id"], status="synced", tg_msg_id=msg_id, reason=None)
            self.report.posted.append(label)
        self.report.upload_backlog = self.db.one(
            "SELECT COUNT(*) c FROM sp_tracks WHERE status='approved' AND in_playlist=1")["c"]
        if self.report.upload_backlog:
            self.log(f"Ещё {self.report.upload_backlog} трек(ов) ждут публикации "
                     f"(лимит {limit} за запуск, см. max_uploads_per_run)")

    async def _upload(self, s) -> int:
        tmp = Path(tempfile.mkdtemp(dir=self.cfg.cache_dir))
        try:
            src, ydur = await asyncio.to_thread(youtube.download_mp3, s["yt_url"], tmp, self.cfg.audio_quality)
            cover = await asyncio.to_thread(youtube.fetch_cover, s["image_url"], tmp / "cover.jpg")
            artist = ", ".join(artists_of(s))
            tagged = youtube.tag_mp3(src, tmp / "tagged.mp3", title=s["name"], artist=artist,
                                     album=s["album"], cover=cover)
            final = tmp / safe_filename(f"{artist} - {s['name']}.mp3")
            tagged.rename(final)
            caption = ""
            if self.cfg.caption_template:
                try:
                    caption = self.cfg.caption_template.format(
                        artist=esc(artist), title=esc(s["name"]), album=esc(s["album"]), spotify=s["url"] or "")
                except (KeyError, IndexError, ValueError):
                    caption = self.cfg.caption_template
            return await self.tg.send_audio(final, title=s["name"], performer=artist,
                                            duration=ydur or (s["duration_ms"] or 0) // 1000,
                                            thumb=cover, caption=caption)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ======================= уведомления =======================
def build_notification(cfg: Config, db: DB, report: Report) -> tuple[str | None, list, list]:
    new_tg = db.q("SELECT * FROM tg_tracks WHERE status='review' AND notified=0 ORDER BY msg_id")
    new_sp = db.q("SELECT * FROM sp_tracks WHERE status='review' AND in_playlist=1 AND notified=0 ORDER BY id")
    if not (report.changed() or new_tg or new_sp or cfg.notify_when_nothing):
        return None, [], []
    L = ["🎵 <b>Синхронизация плейлиста</b>" + (" — пробный запуск, ничего не изменено" if report.dry_run else "")]

    def listing(items: list[str], cap: int = 25) -> None:
        for it in items[:cap]:
            L.append(f"  • {esc(it)}")
        if len(items) > cap:
            L.append(f"  … и ещё {len(items) - cap}")

    if report.added_to_spotify:
        L.append(f"\n➕ Добавлено в Spotify: <b>{len(report.added_to_spotify)}</b>")
        listing(report.added_to_spotify)
    if report.posted:
        L.append(f"\n📤 Опубликовано в канал: <b>{len(report.posted)}</b>")
        listing(report.posted)
    if report.upload_backlog:
        L.append(f"⏳ Ждут публикации (лимит за запуск): {report.upload_backlog}")
    if report.linked:
        L.append(f"\n🔗 Сопоставлено с уже существующими: {report.linked}")
    if report.errors:
        L.append("\n❗ <b>Ошибки:</b>")
        listing(report.errors, 10)
    if new_tg or new_sp:
        L.append(f"\n⚠️ <b>Не синхронизировались — нужна ваша проверка ({len(new_tg) + len(new_sp)}):</b>")
        for r in new_tg:
            url = post_link(db, r["msg_id"])
            name = f'<a href="{esc(url)}">{esc(tg_label(r))}</a>' if url else esc(tg_label(r))
            L.append(f"📥 {name} — {esc(r['reason'])}")
        for s in new_sp:
            name = f'<a href="{esc(s["url"])}">{esc(sp_label(s))}</a>' if s["url"] else esc(sp_label(s))
            extra = ""
            if s["dup_msg_id"] and post_link(db, s["dup_msg_id"]):
                extra = f' (<a href="{esc(post_link(db, s["dup_msg_id"]))}">похожий пост</a>)'
            L.append(f"🎧 {name} — {esc(s['reason'])}{extra}")
    total = review_count(db)
    if total:
        L.append(f"\nВ очереди разбора: <b>{total}</b>. Разобрать: /review в боте или <code>musicsync review</code>")
    return "\n".join(L), [r["msg_id"] for r in new_tg], [s["id"] for s in new_sp]


def send_notification(cfg: Config, db: DB, report: Report, log: Log = print) -> None:
    text, tg_ids, sp_ids = build_notification(cfg, db, report)
    if not text:
        return
    if report.dry_run:
        log("\n" + html_to_text(text))
        return
    chat = admin_chat(cfg, db)
    if not chat:
        log("⚠ Бот не привязан к чату (musicsync setup), уведомление только здесь:\n" + html_to_text(text))
        return
    try:
        Bot(cfg.bot_token).send(chat, text)
    except BotError as e:
        log(f"⚠ Не удалось отправить уведомление: {e}\n" + html_to_text(text))
        return
    for m in tg_ids:
        db.update_tg(m, notified=1)
    for i in sp_ids:
        db.update_sp(i, notified=1)


def notify_error(cfg: Config, text: str) -> None:
    try:
        db = DB(cfg.db_path)
        chat = admin_chat(cfg, db)
        if chat:
            Bot(cfg.bot_token).send(chat, f"❌ <b>Синхронизация не удалась</b>\n<code>{esc(text[:3000])}</code>")
    except Exception:  # noqa: BLE001
        pass


def run_sync(cfg: Config, *, dry_run: bool = False, tg_to_sp: bool | None = None, sp_to_tg: bool | None = None,
             log: Log = print, wait_lock: bool = True) -> Report:
    tmpdir = None
    if dry_run:  # работаем на копии базы, реальная не меняется
        tmpdir = tempfile.mkdtemp(dir=cfg.cache_dir)
        src = DB(cfg.db_path)
        copy_path = Path(tmpdir) / "state.db"
        dst = sqlite3.connect(copy_path)
        src.conn.backup(dst)
        dst.close()
        src.close()
        db = DB(copy_path)
    else:
        db = DB(cfg.db_path)
    try:
        with sync_lock(cfg.data_dir, wait=wait_lock):
            syncer = Syncer(cfg, db, dry_run=dry_run, log=log)
            report = asyncio.run(syncer.run(tg_to_sp, sp_to_tg))
            if not dry_run:
                db.set_meta("last_sync", now())
            send_notification(cfg, db, report, log)
            log(f"Готово. В очереди разбора: {review_count(db)}")
            return report
    finally:
        db.close()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ======================= очередь разбора =======================
def review_queue(db: DB) -> list[tuple[str, sqlite3.Row]]:
    items: list[tuple[str, sqlite3.Row]] = [("t", r) for r in db.q("SELECT * FROM tg_tracks WHERE status='review' ORDER BY msg_id")]
    items += [("s", r) for r in db.q("SELECT * FROM sp_tracks WHERE status='review' AND in_playlist=1 ORDER BY added_at, id")]
    return items


def get_item(db: DB, kind: str, item_id: int):
    if kind == "t":
        return db.one("SELECT * FROM tg_tracks WHERE msg_id=?", item_id)
    return db.one("SELECT * FROM sp_tracks WHERE id=?", item_id)


def item_id(kind: str, row) -> int:
    return row["msg_id"] if kind == "t" else row["id"]


def render(db: DB, kind: str, row, as_html: bool = True) -> tuple[str, list[tuple[str, str]]]:
    """Текст карточки и варианты действий [(подпись, действие)]."""
    def a(text: str, url: str | None) -> str:
        if as_html:
            return f'<a href="{esc(url)}">{esc(text)}</a>' if url else esc(text)
        return f"{text} ({url})" if url else text

    def b(text: str) -> str:
        return f"<b>{esc(text)}</b>" if as_html else text

    L: list[str] = []
    opts: list[tuple[str, str]] = []
    cands = loads(row["candidates"], []) or []
    if kind == "t":
        L.append("📥 " + b("Трек из канала → Spotify"))
        L.append(a(tg_label(row), post_link(db, row["msg_id"])) + f" ({tm.fmt_duration(row['duration'])})")
        if row["file_name"]:
            L.append(("Файл: " + esc(row["file_name"])) if as_html else "Файл: " + row["file_name"])
        sh = loads(row["shazam"]) or {}
        if sh.get("title"):
            L.append(f"Shazam: {esc(sh.get('artist')) if as_html else sh.get('artist')} — "
                     f"{esc(sh['title']) if as_html else sh['title']}")
        L.append("Причина: " + (esc(row["reason"]) if as_html else (row["reason"] or "")))
        if cands:
            L.append("\n" + b("Варианты в Spotify:"))
            for i, c in enumerate(cands, 1):
                L.append(f"{i}. " + a(cand_label(c), c.get("url"))
                         + f" ({tm.fmt_duration((c.get('duration_ms') or 0) / 1000)}) · {round((c.get('score') or 0) * 100)}%")
                opts.append((str(i), f"p{i - 1}"))
        opts += [("❌ Нет в Spotify", "ig"), ("⏭ Позже", "later")]
        L.append("\nИли пришлите ссылку на трек в Spotify.")
    else:
        dur = (row["duration_ms"] or 0) / 1000
        L.append("🎧 " + b("Трек из Spotify → канал"))
        L.append(a(sp_label(row), row["url"]) + f" ({tm.fmt_duration(dur)})")
        L.append("Причина: " + (esc(row["reason"]) if as_html else (row["reason"] or "")))
        if row["dup_msg_id"]:
            dup = db.one("SELECT * FROM tg_tracks WHERE msg_id=?", row["dup_msg_id"])
            if dup:
                L.append("Похожий пост в канале: " + a(tg_label(dup), post_link(db, dup["msg_id"])))
                opts.append(("🔗 Это он, уже есть", "dup"))
        if cands:
            L.append("\n" + b("Варианты на YouTube:"))
            for i, c in enumerate(cands, 1):
                L.append(f"{i}. " + a(c["title"], c["url"]) + (f" — {esc(c['channel']) if as_html else c['channel']}")
                         + f" ({tm.fmt_duration(c.get('duration'))}) · {round((c.get('score') or 0) * 100)}%")
                opts.append((str(i), f"p{i - 1}"))
        opts += [("🚫 Не публиковать", "ig"), ("⏭ Позже", "later")]
        L.append("\nИли пришлите ссылку на YouTube.")
    return "\n".join(L), opts


def decide(cfg: Config, db: DB, kind: str, iid: int, action: str, value: str | None = None) -> str:
    """Применить решение пользователя к элементу очереди. Возвращает короткий итог."""
    row = get_item(db, kind, iid)
    if not row or row["status"] != "review":
        return "Этот трек уже разобран."
    cands = loads(row["candidates"], []) or []
    if kind == "t":
        if action.startswith("p"):
            c = cands[int(action[1:])]
            res = approve_tg(db, iid, c, c.get("score") or 1.0, "выбран вручную")
            return f"✅ {cand_label(c)}" + (" — уже был в плейлисте" if res == "linked" else " — будет добавлен в Spotify")
        if action == "uri":
            uri = parse_track_uri(value or "")
            if not uri:
                return "Не вижу ссылки на трек Spotify."
            track = make_spotify(cfg).track(uri)
            res = approve_tg(db, iid, track, 1.0, "указан вручную")
            return f"✅ {cand_label(track)}" + (" — уже был в плейлисте" if res == "linked" else " — будет добавлен в Spotify")
        if action == "ig":
            db.update_tg(iid, status="ignored", reason="помечен: нет в Spotify")
            return "❌ Помечен: нет в Spotify"
    else:
        if action.startswith("p"):
            c = cands[int(action[1:])]
            db.update_sp(iid, status="approved", yt_url=c["url"], reason=None)
            return f"✅ Опубликую: {c['title']}"
        if action == "yt":
            url = youtube.parse_url(value or "")
            if not url:
                return "Не вижу ссылки на YouTube."
            db.update_sp(iid, status="approved", yt_url=url, reason=None)
            return f"✅ Опубликую с {url}"
        if action == "dup" and row["dup_msg_id"]:
            link(db, row["dup_msg_id"], iid, row["uri"])
            return "🔗 Связан с существующим постом"
        if action == "ig":
            db.update_sp(iid, status="ignored", reason="помечен: не публиковать")
            return "🚫 Не будет опубликован"
    return "Неизвестное действие."


def apply_decisions(cfg: Config, *, uploads: bool, log: Log = print) -> Report | None:
    """Сразу выполнить одобренное (добавить в Spotify и, если uploads, залить в канал).

    Если сейчас идёт синхронизация, возвращает None: применится при следующем запуске.
    """
    db = DB(cfg.db_path)
    try:
        with sync_lock(cfg.data_dir, wait=False):
            syncer = Syncer(cfg, db, log=log)
            syncer.apply_tg_to_sp()
            pending = db.one("SELECT COUNT(*) c FROM sp_tracks WHERE status='approved' AND in_playlist=1")["c"]
            if uploads and pending:
                async def go():
                    async with TG(cfg) as tg:
                        syncer.tg = tg
                        await syncer.apply_sp_to_tg()
                asyncio.run(go())
            return syncer.report
    except LockBusy:
        return None
    finally:
        db.close()
