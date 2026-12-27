"""Тонкая обёртка над Telegram Bot API (уведомления и разбор очереди)."""
from __future__ import annotations

import html

import httpx

LIMIT = 4000


class BotError(Exception):
    pass


def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def chunks(text: str, limit: int = LIMIT) -> list[str]:
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            parts.append(cur)
            cur = ""
        cur += (("\n" if cur else "") + line)
    if cur:
        parts.append(cur)
    return parts


class Bot:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.http = httpx.Client(timeout=httpx.Timeout(70, connect=15))

    def call(self, method: str, **params):
        params = {k: v for k, v in params.items() if v is not None}
        try:
            r = self.http.post(self.base + method, json=params)
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise BotError(f"{method}: {e}") from e
        if not data.get("ok"):
            raise BotError(f"{method}: {data.get('description')}")
        return data["result"]

    def send(self, chat_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> None:
        parts = chunks(text)
        for i, part in enumerate(parts):
            markup = None
            if buttons and i == len(parts) - 1:
                markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
            self.call("sendMessage", chat_id=chat_id, text=part, parse_mode="HTML",
                      link_preview_options={"is_disabled": True}, reply_markup=markup)

    def edit(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text[:LIMIT],
                      parse_mode="HTML", link_preview_options={"is_disabled": True})
        except BotError:
            pass

    def answer(self, callback_id: str, text: str | None = None) -> None:
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except BotError:
            pass

    def updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        return self.call("getUpdates", offset=offset, timeout=timeout,
                         allowed_updates=["message", "callback_query"])
