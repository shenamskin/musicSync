"""Командная строка: musicsync <команда>."""
from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import time
import traceback
from pathlib import Path

from . import config as config_mod
from . import core, schedule
from .botapi import Bot, BotError
from .db import DB, LockBusy


def cmd_setup(cfg, args) -> None:
    db = DB(cfg.db_path)
    print("=== 1/4 Telegram (ваш аккаунт) ===")
    from .tg import TG

    async def tg_login():
        tg = TG(cfg)
        await tg.client.connect()
        try:
            await tg.login_interactive()
            me = await tg.client.get_me()
            db.set_meta("channel_link_prefix", tg.link_prefix())
            db.set_meta("channel_title", getattr(tg.entity, "title", "") or "")
            print(f"✅ Вошли как {me.first_name}. Канал: «{getattr(tg.entity, 'title', '?')}»")
        finally:
            await tg.client.disconnect()
    asyncio.run(tg_login())
    (cfg.data_dir / "telegram.session").chmod(0o600)

    print("\n=== 2/4 Spotify ===")
    sp = core.make_spotify(cfg)
    if args.spotify_relogin or not sp.is_authorized():
        sp.authorize_interactive()
    me = sp.me()
    pl = sp.playlist_info(cfg.sp_playlist_id)
    print(f"✅ Spotify: {me.get('display_name') or me.get('id')}. Плейлист: «{pl.get('name')}»")
    owner = (pl.get("owner") or {}).get("id")
    if owner and owner != me.get("id"):
        print("⚠ Плейлист принадлежит другому пользователю: добавлять в него можно, только если вы соавтор.")

    print("\n=== 3/4 Бот для уведомлений ===")
    bot = Bot(cfg.bot_token)
    info = bot.call("getMe")
    chat = core.admin_chat(cfg, db)
    if not chat or args.rebind_bot:
        print(f"Откройте https://t.me/{info['username']} и нажмите «Start» (или отправьте боту любое сообщение).")
        print("Жду до 3 минут…")
        deadline, offset = time.time() + 180, None
        try:
            bot.call("deleteWebhook")
        except BotError:
            pass
        while time.time() < deadline and not chat:
            for u in bot.updates(offset, timeout=20):
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                if msg.get("chat", {}).get("type") == "private":
                    chat = msg["chat"]["id"]
                    break
        if offset:
            bot.updates(offset, timeout=0)  # подтвердить прочитанные апдейты
        if not chat:
            raise SystemExit("Не дождался сообщения боту. Запустите setup ещё раз.")
        db.set_meta("bot_chat_id", chat)
    bot.send(chat, "✅ musicSync подключён. Сюда будут приходить предупреждения о треках, "
                   "которые не синхронизировались. /help — команды.")
    print(f"✅ Бот @{info['username']} привязан к вашему чату.")

    print("\n=== 4/4 Проверка окружения ===")
    from . import shazam, youtube
    print(("✅" if shutil.which("ffmpeg") else "❌") + " ffmpeg (нужен для mp3 из YouTube)")
    js_ok = any(shutil.which(k) for k in youtube.BASE_OPTS["js_runtimes"])
    print(("✅" if js_ok else "❌") + " JS-рантайм для YouTube (node или deno)")
    print(("✅" if shazam.available() else "⚠") + " shazamio (распознавание по звуку)")
    print("\nДальше: musicsync sync --dry-run  — пробный запуск, ничего не меняет.")


def cmd_sync(cfg, args) -> None:
    tg2sp = sp2tg = None
    if args.only == "tg2sp":
        tg2sp, sp2tg = True, False
    elif args.only == "sp2tg":
        tg2sp, sp2tg = False, True
    try:
        core.run_sync(cfg, dry_run=args.dry_run, tg_to_sp=tg2sp, sp_to_tg=sp2tg)
    except LockBusy:
        print("Синхронизация уже идёт в другом процессе.")
    except KeyboardInterrupt:
        raise
    except Exception as e:
        if not args.dry_run:
            core.notify_error(cfg, f"{type(e).__name__}: {e}")
        traceback.print_exc()
        sys.exit(1)


def cmd_status(cfg, args) -> None:
    from .bot import status_text
    db = DB(cfg.db_path)
    print(core.html_to_text(status_text(db)))
    print()
    print(schedule.status())
    q = core.review_queue(db)
    if q:
        print(f"\nОчередь разбора ({len(q)}):")
        for kind, r in q:
            label = core.tg_label(r) if kind == "t" else core.sp_label(r)
            link = core.post_link(db, r["msg_id"]) if kind == "t" else r["url"]
            print(f"  {'📥' if kind == 't' else '🎧'} {label} — {r['reason']}" + (f"\n     {link}" if link else ""))


def cmd_retry(cfg, args) -> None:
    db = DB(cfg.db_path)
    statuses = ("review", "ignored") if args.include_ignored else ("review",)
    marks = ",".join("?" * len(statuses))
    a = db.x(f"UPDATE tg_tracks SET status='new', notified=0 WHERE status IN ({marks})", *statuses).rowcount
    b = db.x(f"UPDATE sp_tracks SET status='new', notified=0, dup_msg_id=NULL WHERE status IN ({marks})", *statuses).rowcount
    if args.shazam:
        db.x("UPDATE tg_tracks SET shazam=NULL WHERE status='new'")
    print(f"Вернул в обработку: из канала {a}, из Spotify {b}. Запустите musicsync sync.")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="musicsync", description="Синхронизация плейлиста Telegram-канала и Spotify")
    p.add_argument("--config", type=Path, help="путь к config.toml")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="вход в Telegram и Spotify, привязка бота")
    s.add_argument("--spotify-relogin", action="store_true", help="войти в Spotify заново")
    s.add_argument("--rebind-bot", action="store_true", help="заново привязать чат с ботом")

    s = sub.add_parser("sync", help="синхронизировать сейчас")
    s.add_argument("--dry-run", action="store_true", help="только показать, что будет сделано")
    s.add_argument("--only", choices=["tg2sp", "sp2tg"], help="только в одну сторону")

    sub.add_parser("review", help="разобрать проблемные треки в терминале")
    sub.add_parser("status", help="сводка, очередь разбора и расписание")

    s = sub.add_parser("retry", help="заново попробовать сопоставить треки из очереди разбора")
    s.add_argument("--include-ignored", action="store_true", help="и пропущенные тоже")
    s.add_argument("--shazam", action="store_true", help="и заново распознать по звуку")

    s = sub.add_parser("bot", help="бот: run — в этом терминале, on/off — в фоне")
    s.add_argument("action", nargs="?", default="run", choices=["run", "on", "off", "status"])

    s = sub.add_parser("auto", help="автосинхронизация по расписанию")
    s.add_argument("action", choices=["on", "off", "status"])
    g = s.add_mutually_exclusive_group()
    g.add_argument("--every", help="интервал: 30min, 1h, 6h, 1d (по умолчанию 1h)")
    g.add_argument("--at", help="расписание systemd: daily, '*-*-* 09:00', 'Mon..Fri 20:00'")

    args = p.parse_args(argv)

    if args.cmd == "auto":
        if args.action == "on":
            config_mod.load(args.config)  # проверить, что конфиг в порядке
            schedule.auto_on(args.every, args.at)
        elif args.action == "off":
            schedule.auto_off()
        else:
            print(schedule.status())
        return
    if args.cmd == "bot" and args.action in ("on", "off", "status"):
        if args.action == "on":
            config_mod.load(args.config)
            schedule.bot_on()
        elif args.action == "off":
            schedule.bot_off()
        else:
            print(schedule.status())
        return

    try:
        cfg = config_mod.load(args.config)
    except config_mod.ConfigError as e:
        raise SystemExit(f"Ошибка конфигурации: {e}")

    if args.cmd == "setup":
        cmd_setup(cfg, args)
    elif args.cmd == "sync":
        cmd_sync(cfg, args)
    elif args.cmd == "review":
        from . import review_cli
        review_cli.run(cfg)
    elif args.cmd == "status":
        cmd_status(cfg, args)
    elif args.cmd == "retry":
        cmd_retry(cfg, args)
    elif args.cmd == "bot":
        from . import bot
        try:
            bot.run(cfg)
        except KeyboardInterrupt:
            print("\nБот остановлен.")
