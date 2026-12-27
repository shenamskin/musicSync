"""Разбор очереди в терминале."""
from __future__ import annotations

from . import core
from .config import Config
from .db import DB
from .spotify import SpotifyError


def run(cfg: Config) -> None:
    db = DB(cfg.db_path)
    skipped: set[tuple[str, int]] = set()
    decided = 0
    try:
        while True:
            queue = [(k, r) for k, r in core.review_queue(db) if (k, core.item_id(k, r)) not in skipped]
            if not queue:
                print("\nОчередь разбора пуста." if not skipped else f"\nОтложено: {len(skipped)}.")
                break
            kind, row = queue[0]
            iid = core.item_id(kind, row)
            text, opts = core.render(db, kind, row, as_html=False)
            print("\n" + "─" * 60 + f"\nОсталось: {len(queue)}\n" + text)
            picks = [a for _, a in opts if a.startswith("p")]
            hint = (f"[1-{len(picks)}] выбрать · " if picks else "")
            hint += "n — нет в Spotify" if kind == "t" else "n — не публиковать"
            if any(a == "dup" for _, a in opts):
                hint += " · d — это тот же пост"
            hint += " · s — позже · q — выйти · или вставьте ссылку"
            ans = input(hint + "\n> ").strip()
            if ans.lower() == "q":
                break
            if ans.lower() in ("s", ""):
                skipped.add((kind, iid))
                continue
            if ans.isdigit():
                action, value = f"p{int(ans) - 1}", None
            elif ans.lower() == "n":
                action, value = "ig", None
            elif ans.lower() == "d":
                action, value = "dup", None
            else:
                action, value = ("uri" if kind == "t" else "yt"), ans
            try:
                res = core.decide(cfg, db, kind, iid, action, value)
            except (IndexError, ValueError):
                res = "Неверный вариант."
            except SpotifyError as e:
                res = f"Spotify: {e}"
            print(res)
            if res.startswith(("✅", "❌", "🚫", "🔗")):
                decided += 1
    finally:
        db.close()
    if decided:
        print("\nПрименяю решения (Spotify и публикация в канал)…")
        rep = core.apply_decisions(cfg, uploads=True)
        if rep is None:
            print("Сейчас идёт синхронизация — решения применятся в ней или в следующей.")
        else:
            print(f"Добавлено в Spotify: {len(rep.added_to_spotify)}, опубликовано в канал: {len(rep.posted)}")
