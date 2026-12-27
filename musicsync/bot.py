"""Режим бота: уведомления, разбор очереди кнопками, /sync по команде."""
from __future__ import annotations

import time

from . import core
from .botapi import Bot, BotError, esc
from .config import Config
from .db import DB, LockBusy, loads
from .spotify import SpotifyError, parse_track_uri
from . import youtube

HELP = (
    "🎵 <b>musicSync</b>\n"
    "/review — разобрать треки, которые не синхронизировались\n"
    "/status — сводка\n"
    "/sync — синхронизировать сейчас\n"
    "/help — эта справка"
)


def status_text(db: DB) -> str:
    def cnt(table: str, extra: str = "") -> dict:
        return {r["status"]: r["c"] for r in db.q(f"SELECT status, COUNT(*) c FROM {table} {extra} GROUP BY status")}

    t, s = cnt("tg_tracks"), cnt("sp_tracks", "WHERE in_playlist=1")
    names = {"synced": "синхронизировано", "review": "ждут разбора", "approved": "в очереди на выполнение",
             "ignored": "пропущено", "new": "ещё не обработано"}

    def fmt(d: dict) -> str:
        return "\n".join(f"  {names.get(k, k)}: {v}" for k, v in sorted(d.items())) or "  —"

    last = db.get_meta("last_sync") or "ещё не было"
    title = db.get_meta("channel_title") or "канал"
    return (f"📊 <b>Состояние</b>\nПоследняя синхронизация: {esc(last)}\n\n"
            f"<b>{esc(title)}</b> (треков: {sum(t.values())})\n{fmt(t)}\n\n"
            f"<b>Плейлист Spotify</b> (треков: {sum(s.values())})\n{fmt(s)}")


class ReviewBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = DB(cfg.db_path)
        self.bot = Bot(cfg.bot_token)
        self.chat = core.admin_chat(cfg, self.db)
        self.current: tuple[str, int] | None = None
        self.skipped: set[tuple[str, int]] = set()

    def say(self, text: str, buttons=None) -> None:
        self.bot.send(self.chat, text, buttons)

    # ---------- очередь ----------
    def show_next(self) -> None:
        queue = [(k, r) for k, r in core.review_queue(self.db) if (k, core.item_id(k, r)) not in self.skipped]
        if not queue:
            self.current = None
            left = core.review_count(self.db)
            self.say("🎉 Разбирать больше нечего." if not left else
                     f"Остались отложенные ({left}). /review — пройти их ещё раз.")
            self.flush(uploads=True)
            return
        kind, row = queue[0]
        iid = core.item_id(kind, row)
        self.current = (kind, iid)
        text, opts = core.render(self.db, kind, row, as_html=True)
        text = f"<i>Осталось: {len(queue)}</i>\n" + text
        picks = [(lbl, f"{kind}:{iid}:{act}") for lbl, act in opts if act.startswith("p")]
        rest = [(lbl, f"{kind}:{iid}:{act}") for lbl, act in opts if not act.startswith("p")]
        buttons = [picks[i:i + 5] for i in range(0, len(picks), 5)] + [rest]
        self.say(text, buttons)

    def flush(self, uploads: bool) -> None:
        """Выполнить одобренное: добавить в Spotify сразу, заливку в канал делаем в конце разбора."""
        try:
            rep = core.apply_decisions(self.cfg, uploads=uploads, log=lambda m: None)
        except Exception as e:  # noqa: BLE001
            self.say(f"❗ Не получилось применить: <code>{esc(e)}</code>")
            return
        if rep is None:
            self.say("⏳ Сейчас идёт синхронизация — решения применятся в ней или в следующей.")
            return
        parts = []
        if rep.added_to_spotify:
            parts.append(f"➕ В Spotify: {len(rep.added_to_spotify)}")
        if rep.posted:
            parts.append(f"📤 В канал: {len(rep.posted)}")
        if rep.upload_backlog and uploads:
            parts.append(f"⏳ ждут публикации: {rep.upload_backlog}")
        if parts:
            self.say(" · ".join(parts))

    def handle_decision(self, kind: str, iid: int, action: str, value: str | None = None) -> str:
        if action == "later":
            self.skipped.add((kind, iid))
            return "⏭ Отложено"
        try:
            res = core.decide(self.cfg, self.db, kind, iid, action, value)
        except SpotifyError as e:
            return f"❗ Spotify: {e}"
        except (IndexError, ValueError):
            return "Неверный вариант."
        if res.startswith("✅") and kind == "t":
            self.flush(uploads=False)
        return res

    # ---------- обработка апдейтов ----------
    def on_message(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if cmd in ("/start", "/help"):
            self.say(HELP)
        elif cmd == "/review":
            self.skipped.clear()
            self.show_next()
        elif cmd == "/status":
            self.say(status_text(self.db))
        elif cmd == "/sync":
            self.say("🔄 Запускаю синхронизацию, это может занять несколько минут…")
            try:
                core.run_sync(self.cfg, log=lambda m: None, wait_lock=False)
            except LockBusy:
                self.say("Синхронизация уже идёт.")
            except Exception as e:  # noqa: BLE001
                self.say(f"❌ Ошибка: <code>{esc(e)}</code>")
            else:
                if not core.review_count(self.db):
                    self.say("✅ Готово, проблем нет.")
        elif self.current and (parse_track_uri(text) or youtube.parse_url(text)):
            kind, iid = self.current
            if kind == "t" and parse_track_uri(text):
                self.say(self.handle_decision(kind, iid, "uri", text))
            elif kind == "s" and youtube.parse_url(text):
                self.say(self.handle_decision(kind, iid, "yt", text))
            else:
                self.say("Для этого трека нужна ссылка " + ("на Spotify." if kind == "t" else "на YouTube."))
                return
            self.show_next()
        else:
            self.say(HELP)

    def on_callback(self, cb: dict) -> None:
        data = cb.get("data") or ""
        try:
            kind, iid, action = data.split(":", 2)
            iid = int(iid)
        except ValueError:
            self.bot.answer(cb["id"])
            return
        self.bot.answer(cb["id"])
        res = self.handle_decision(kind, iid, action)
        m = cb.get("message") or {}
        if m.get("message_id"):
            row = core.get_item(self.db, kind, iid)
            title = core.tg_label(row) if row is not None and kind == "t" else (core.sp_label(row) if row is not None else "")
            self.bot.edit(self.chat, m["message_id"], f"{esc(title)}\n{esc(res)}")
        self.show_next()

    def run(self) -> None:
        if not self.chat:
            raise SystemExit("Бот не привязан к вашему чату. Запустите: musicsync setup")
        self.bot.call("setMyCommands", commands=[
            {"command": "review", "description": "Разобрать проблемные треки"},
            {"command": "status", "description": "Сводка"},
            {"command": "sync", "description": "Синхронизировать сейчас"},
        ])
        offset = None
        print("Бот запущен. Ctrl+C — остановить.")
        while True:
            try:
                updates = self.bot.updates(offset)
            except BotError as e:
                print(f"Bot API: {e}")
                time.sleep(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    if "message" in u and u["message"]["chat"]["id"] == self.chat:
                        self.on_message(u["message"])
                    elif "callback_query" in u and u["callback_query"]["from"]["id"] == self.chat:
                        self.on_callback(u["callback_query"])
                except BotError as e:
                    print(f"Bot API: {e}")
                except Exception as e:  # noqa: BLE001
                    print(f"Ошибка обработки: {e!r}")
                    try:
                        self.say(f"❗ Ошибка: <code>{esc(e)}</code>")
                    except BotError:
                        pass


def run(cfg: Config) -> None:
    ReviewBot(cfg).run()
