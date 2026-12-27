"""Мини-клиент Spotify Web API (Authorization Code + PKCE).

Учитывает изменения API 2026 года: эндпоинты /playlists/{id}/items вместо /tracks,
поле item вместо track, limit поиска не больше 10, редирект только через 127.0.0.1.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

API = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = "playlist-read-private playlist-read-collaborative playlist-modify-public playlist-modify-private"


class SpotifyError(Exception):
    pass


def parse_track_uri(text: str) -> str | None:
    m = re.search(r"(?:open\.spotify\.com/(?:intl-\w+/)?track/|spotify:track:)([A-Za-z0-9]{22})", text or "")
    return f"spotify:track:{m.group(1)}" if m else None


def simplify(t: dict, added_at: str | None = None) -> dict:
    images = (t.get("album") or {}).get("images") or []
    # ближе к 300px — подходит для обложки в Telegram
    image = min(images, key=lambda i: abs((i.get("width") or 300) - 300))["url"] if images else None
    return {
        "uri": t["uri"],
        "id": t.get("id"),
        "name": t.get("name") or "",
        "artists": [a.get("name", "") for a in t.get("artists") or []],
        "album": (t.get("album") or {}).get("name"),
        "duration_ms": t.get("duration_ms"),
        "isrc": (t.get("external_ids") or {}).get("isrc"),
        "image_url": image,
        "url": (t.get("external_urls") or {}).get("spotify")
               or (f"https://open.spotify.com/track/{t['id']}" if t.get("id") else None),
        "added_at": added_at,
        "is_local": bool(t.get("is_local")),
    }


class Spotify:
    def __init__(self, client_id: str, redirect_uri: str, token_path: Path):
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.token_path = Path(token_path)
        self.http = httpx.Client(timeout=30)
        self._tok: dict | None = None

    # ---------- авторизация ----------
    def authorize_interactive(self) -> None:
        verifier = secrets.token_urlsafe(64)[:100]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        url = AUTH_URL + "?" + urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": self.redirect_uri,
            "scope": SCOPES, "state": state, "code_challenge_method": "S256", "code_challenge": challenge,
        })
        parsed = urlparse(self.redirect_uri)
        if parsed.hostname not in ("127.0.0.1", "::1"):
            raise SpotifyError("redirect_uri должен быть вида http://127.0.0.1:ПОРТ/callback "
                               "(Spotify больше не принимает localhost)")
        result: dict = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                q = parse_qs(urlparse(self.path).query)
                if urlparse(self.path).path != parsed.path:
                    self.send_response(404); self.end_headers(); return
                result.update({k: v[0] for k, v in q.items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                ok = "code" in result
                self.wfile.write(("<h2>" + ("Готово, можно закрыть вкладку." if ok else
                                  "Ошибка авторизации: " + result.get("error", "?")) + "</h2>").encode())

            def log_message(self, *a):
                pass

        server = HTTPServer((parsed.hostname, parsed.port or 80), Handler)
        print("Открываю браузер для входа в Spotify. Если не открылся, перейдите по ссылке:\n" + url)
        webbrowser.open(url)
        while not result:
            server.handle_request()
        server.server_close()
        if result.get("state") != state or "code" not in result:
            raise SpotifyError(f"Авторизация не удалась: {result.get('error', 'неверный state')}")
        r = self.http.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "code": result["code"], "redirect_uri": self.redirect_uri,
            "client_id": self.client_id, "code_verifier": verifier,
        })
        self._save_token(r)

    def _save_token(self, r: httpx.Response) -> None:
        if r.status_code != 200:
            raise SpotifyError(f"Spotify не выдал токен: {r.status_code} {r.text}")
        data = r.json()
        old = self._load_token() or {}
        tok = {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token") or old.get("refresh_token"),
            "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60,
        }
        self.token_path.write_text(json.dumps(tok))
        self.token_path.chmod(0o600)
        self._tok = tok

    def _load_token(self) -> dict | None:
        if self._tok:
            return self._tok
        if self.token_path.exists():
            self._tok = json.loads(self.token_path.read_text())
        return self._tok

    def is_authorized(self) -> bool:
        return bool((self._load_token() or {}).get("refresh_token"))

    def _access_token(self, force_refresh: bool = False) -> str:
        tok = self._load_token()
        if not tok or not tok.get("refresh_token"):
            raise SpotifyError("Нет входа в Spotify. Запустите: musicsync setup")
        if force_refresh or time.time() >= tok["expires_at"]:
            r = self.http.post(TOKEN_URL, data={
                "grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": self.client_id,
            })
            if r.status_code == 400:
                raise SpotifyError("Вход в Spotify истёк или отозван. Запустите заново: musicsync setup")
            self._save_token(r)
        return self._tok["access_token"]

    # ---------- запросы ----------
    def request(self, method: str, path: str, **kw) -> dict:
        url = path if path.startswith("http") else API + path
        refreshed = False
        for attempt in range(6):
            r = self.http.request(method, url, headers={"Authorization": f"Bearer {self._access_token()}"}, **kw)
            if r.status_code == 401 and not refreshed:
                self._access_token(force_refresh=True)
                refreshed = True
                continue
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "5"))
                if wait > 600:
                    raise SpotifyError(f"Spotify ограничил запросы на {wait} с. Попробуйте позже.")
                time.sleep(wait + 1)
                continue
            if r.status_code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                try:
                    msg = r.json().get("error", {}).get("message", r.text)
                except ValueError:
                    msg = r.text
                raise SpotifyError(f"{method} {path}: {r.status_code} {msg}")
            return r.json() if r.content else {}
        raise SpotifyError(f"{method} {path}: Spotify не отвечает")

    def me(self) -> dict:
        return self.request("GET", "/me")

    def playlist_info(self, playlist_id: str) -> dict:
        return self.request("GET", f"/playlists/{playlist_id}", params={"fields": "name,owner(id,display_name)"})

    def playlist_tracks(self, playlist_id: str) -> list[dict]:
        out: list[dict] = []
        url = f"/playlists/{playlist_id}/items"
        params: dict | None = {"limit": 50, "offset": 0, "additional_types": "track"}
        while url:
            data = self.request("GET", url, params=params)
            for e in data.get("items") or []:
                it = e.get("item") or e.get("track")  # 'track' — старое имя поля
                if not it or it.get("type", "track") != "track" or not it.get("uri"):
                    continue
                out.append(simplify(it, e.get("added_at")))
            url, params = data.get("next"), None
        return out

    def add_tracks(self, playlist_id: str, uris: list[str]) -> None:
        for i in range(0, len(uris), 100):
            self.request("POST", f"/playlists/{playlist_id}/items", json={"uris": uris[i:i + 100]})

    def search(self, query: str, limit: int = 10) -> list[dict]:
        data = self.request("GET", "/search", params={"q": query, "type": "track", "limit": min(limit, 10)})
        return [simplify(t) for t in (data.get("tracks") or {}).get("items") or [] if t]

    def track(self, uri_or_id: str) -> dict:
        tid = uri_or_id.rsplit(":", 1)[-1]
        return simplify(self.request("GET", f"/tracks/{tid}"))
