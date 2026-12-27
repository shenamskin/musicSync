"""Автозапуск через пользовательские юниты systemd: включение, выключение, расписание."""
from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path

from .config import ROOT

UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
SYNC_SERVICE = "musicsync-sync.service"
SYNC_TIMER = "musicsync-sync.timer"
BOT_SERVICE = "musicsync-bot.service"


def _exe() -> str:
    venv = ROOT / ".venv" / "bin" / "musicsync"
    return shlex.quote(str(venv)) if venv.exists() else f"{shlex.quote(sys.executable)} -m musicsync"


def _ctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], text=True, capture_output=True, check=check)


def _write(name: str, text: str) -> None:
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    (UNIT_DIR / name).write_text(text)


def validate_every(every: str) -> str:
    if not re.fullmatch(r"\d+\s*(s|sec|m|min|h|hr|d|day|w)", every.strip()):
        raise SystemExit(f"Не понимаю интервал {every!r}. Примеры: 30min, 1h, 6h, 1d")
    return every.replace(" ", "")


def validate_calendar(at: str) -> str:
    r = subprocess.run(["systemd-analyze", "calendar", at], text=True, capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"Не понимаю расписание {at!r}. Примеры: daily, '*-*-* 09:00', 'Mon..Fri 08,20:00'")
    return at


def auto_on(every: str | None, at: str | None) -> None:
    _write(SYNC_SERVICE, f"""[Unit]
Description=musicSync: синхронизация Telegram <-> Spotify
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory={ROOT}
ExecStart={_exe()} sync
TimeoutStartSec=3h
""")
    if at:
        timing = f"OnCalendar={validate_calendar(at)}\nPersistent=true\n"
        human = f"по расписанию «{at}»"
    else:
        every = validate_every(every or "1h")
        timing = f"OnActiveSec=2min\nOnUnitActiveSec={every}\n"
        human = f"каждые {every}"
    _write(SYNC_TIMER, f"""[Unit]
Description=musicSync: расписание синхронизации

[Timer]
{timing}RandomizedDelaySec=60
Unit={SYNC_SERVICE}

[Install]
WantedBy=timers.target
""")
    _ctl("daemon-reload")
    _ctl("enable", SYNC_TIMER)
    _ctl("restart", SYNC_TIMER)
    print(f"✅ Автосинхронизация включена: {human}.")
    _linger_hint()


def auto_off() -> None:
    _ctl("disable", "--now", SYNC_TIMER, check=False)
    print("⏸ Автосинхронизация выключена. Ручной запуск (musicsync sync) работает как раньше.")


def bot_on() -> None:
    _write(BOT_SERVICE, f"""[Unit]
Description=musicSync: Telegram-бот (уведомления и разбор)
Wants=network-online.target
After=network-online.target

[Service]
WorkingDirectory={ROOT}
ExecStart={_exe()} bot run
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
""")
    _ctl("daemon-reload")
    _ctl("enable", "--now", BOT_SERVICE)
    print("✅ Бот запущен в фоне и будет стартовать вместе с системой.")
    _linger_hint()


def bot_off() -> None:
    _ctl("disable", "--now", BOT_SERVICE, check=False)
    print("⏸ Бот остановлен.")


def status() -> str:
    lines = []
    t_enabled = _ctl("is-enabled", SYNC_TIMER, check=False).stdout.strip() or "не настроен"
    t_active = _ctl("is-active", SYNC_TIMER, check=False).stdout.strip()
    lines.append(f"Автосинхронизация: {'включена' if t_active == 'active' else 'выключена'} ({t_enabled})")
    if t_active == "active":
        nxt = _ctl("show", SYNC_TIMER, "-p", "NextElapseUSecRealtime", "--value", check=False).stdout.strip()
        last = _ctl("show", SYNC_TIMER, "-p", "LastTriggerUSec", "--value", check=False).stdout.strip()
        timing = [ln for ln in (UNIT_DIR / SYNC_TIMER).read_text().splitlines()
                  if ln.startswith(("OnCalendar", "OnUnitActiveSec"))]
        lines.append(f"  правило: {', '.join(timing)}")
        if last:
            lines.append(f"  последний запуск: {last}")
        if nxt:
            lines.append(f"  следующий запуск: {nxt}")
    res = _ctl("show", SYNC_SERVICE, "-p", "Result", "--value", check=False).stdout.strip()
    if res and res != "success" and (UNIT_DIR / SYNC_SERVICE).exists():
        lines.append(f"  ⚠ последний запуск завершился: {res} (журнал: journalctl --user -u {SYNC_SERVICE})")
    b_active = _ctl("is-active", BOT_SERVICE, check=False).stdout.strip()
    lines.append(f"Бот в фоне: {'работает' if b_active == 'active' else 'не запущен'}")
    return "\n".join(lines)


def _linger_hint() -> None:
    import getpass
    r = subprocess.run(["loginctl", "show-user", getpass.getuser(), "-p", "Linger", "--value"],
                       text=True, capture_output=True)
    if r.stdout.strip() != "yes":
        print("ℹ Сейчас это работает, пока вы залогинены. Чтобы работало и без входа в систему:\n"
              "    loginctl enable-linger")
