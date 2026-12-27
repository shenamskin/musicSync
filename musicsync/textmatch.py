"""Разбор названий треков и нечёткое сравнение."""
from __future__ import annotations

import re
import unicodedata

from rapidfuzz import fuzz
from unidecode import unidecode

AUDIO_EXT = re.compile(r"\.(mp3|m4a|flac|ogg|opus|wav|aac|wma|alac|aiff?)$", re.I)
# мусор вроде "(musmore.com)", "[zvukm.net]", "@channel"
SITE_TAG = re.compile(
    r"[\(\[][^\)\]]*\b[\w-]+\.(?:com|ru|net|org|me|cc|su|info|io|fm|top|biz|pro|club|xyz|online|site)\b[^\)\]]*[\)\]]",
    re.I)
BARE_SITE = re.compile(r"\b(?:www\.)?[\w-]+\.(?:com|ru|net|org|me|cc|su|info|fm|top|biz|club|xyz|online|site)\b", re.I)
HANDLE = re.compile(r"(?:@\w+|https?://\S+|t\.me/\S+)")
JUNK_WORDS = re.compile(
    r"\b(?:official\s+(?:music\s+)?(?:video|audio|clip|visualizer)|music\s+video|lyric[s]?\s+video|"
    r"official|audio|lyrics?|visualizer|video\s*clip|hq|hd|4k|\d{3}\s*kbps|mp3|премьера|клип|"
    r"премьера\s+клипа|премьера\s+трека)\b", re.I)
FEAT = re.compile(r"[\(\[]?\s*\b(?:feat|ft|featuring|при\s+уч|при\s+участии)\b\.?\s+[^\)\]\-–—]*[\)\]]?", re.I)
BRACKETS = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
TRACK_NO = re.compile(r"^\s*(?:\d{1,3}\s*[\.\-_)]\s*|\d{1,3}\s+(?=\D))")
SPLIT_DASH = re.compile(r"\s+[-–—]+\s+|\s*[–—]\s*")
ARTIST_SEP = re.compile(r"\s*(?:,|&|\bx\b|\bи\b|\band\b|\bvs\.?\b|;|/|\bfeat\.?\b|\bft\.?\b)\s*", re.I)

# слова, которые меняют версию трека: если они есть только с одной стороны, это другая версия
VARIANT_WORDS = [
    "remix", "rmx", "live", "acoustic", "cover", "karaoke", "instrumental", "sped up", "speed up",
    "slowed", "nightcore", "8d", "reverb", "bass boosted", "radio edit", "extended", "mashup",
    "ремикс", "лайв", "кавер", "минус", "акустика", "remastered", "remaster", "version", "demo",
]
# какие из них явно хуже для автопубликации с YouTube
YT_BAD_WORDS = [
    "live", "cover", "karaoke", "instrumental", "sped up", "speed up", "slowed", "nightcore",
    "8d", "reverb", "bass boosted", "reaction", "lesson", "tutorial", "кавер", "минус",
    "концерт", "караоке", "реакция", "разбор", "текст песни", "1 hour", "1 час", "loop",
]


def _nfkc(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    return s.replace("ё", "е").replace("Ё", "Е")


def clean(s: str | None) -> str:
    """Убрать сайты, хэндлы, «official video» и прочий мусор, оставив регистр."""
    s = _nfkc(s or "")
    s = AUDIO_EXT.sub("", s)
    s = s.replace("_", " ")
    s = SITE_TAG.sub(" ", s)
    s = HANDLE.sub(" ", s)
    s = BARE_SITE.sub(" ", s)
    s = re.sub(r"[\(\[]\s*[\)\]]", " ", JUNK_WORDS.sub(" ", s))
    return re.sub(r"\s+", " ", s).strip(" -–—|.,")


def norm(s: str | None) -> str:
    """Нормализованная форма для сравнения: нижний регистр, без feat и пунктуации."""
    s = clean(s).lower()
    s = FEAT.sub(" ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def core(s: str | None) -> str:
    """Название без скобок и суффиксов вида « - Remastered 2011»."""
    s = clean(s)
    s = BRACKETS.sub(" ", s)
    s = re.split(r"\s+[-–—]\s+", s)[0]
    return norm(s)


def variants(s: str) -> set[str]:
    low = " " + norm(s) + " "
    return {w for w in VARIANT_WORDS if f" {w} " in low}


def _pair_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return max(fuzz.ratio(a, b), fuzz.token_sort_ratio(a, b)) / 100


def sim(a: str, b: str) -> float:
    """Похожесть двух строк с учётом транслитерации (кириллица ↔ латиница)."""
    best = _pair_ratio(a, b)
    ta, tb = unidecode(a).lower(), unidecode(b).lower()
    if (ta, tb) != (a, b):
        best = max(best, _pair_ratio(ta, tb) - 0.03)
    return best


def partial(a: str, b: str) -> float:
    """Насколько a содержится в b (для заголовков YouTube)."""
    if not a or not b:
        return 0.0
    r = fuzz.partial_ratio(a, b) / 100
    ta, tb = unidecode(a).lower(), unidecode(b).lower()
    return max(r, fuzz.partial_ratio(ta, tb) / 100 - 0.03)


def title_sim(q: str, c: str) -> float:
    return max(sim(norm(q), norm(c)), sim(core(q), core(c)))


def split_artists(s: str | None) -> list[str]:
    s = clean(s)
    return [p for p in (norm(x) for x in ARTIST_SEP.split(s)) if p]


def artist_sim(q: str, cand_artists: list[str]) -> float:
    q_parts = split_artists(q)
    c_parts = [norm(a) for a in cand_artists if a]
    if not q_parts or not c_parts:
        return 0.0
    whole = sim(" ".join(q_parts), " ".join(c_parts))
    whole_set = fuzz.token_set_ratio(" ".join(q_parts), " ".join(c_parts)) / 100
    # главный исполнитель запроса должен найтись среди исполнителей кандидата
    first = max(sim(q_parts[0], c) for c in c_parts)
    return max(whole, min(whole_set, first), first * 0.95)


def duration_adjust(q_dur: int | None, c_dur: int | None) -> float:
    if not q_dur or not c_dur:
        return 0.0
    d = abs(q_dur - c_dur)
    if d <= 3:
        return 0.05
    if d <= 10:
        return 0.0
    if d <= 30:
        return -0.1
    return -0.25


def score(q_artist: str | None, q_title: str, q_dur: int | None,
          c_artists: list[str], c_title: str, c_dur: int | None) -> float:
    """Оценка 0..1, насколько кандидат совпадает с запросом."""
    def one(a: str | None, t: str) -> float:
        ts = title_sim(t, c_title)
        if a:
            s = 0.6 * ts + 0.4 * artist_sim(a, c_artists)
        else:
            # исполнитель неизвестен: сравниваем строку целиком с «исполнители + название»
            full = norm(" ".join(c_artists) + " " + c_title)
            s = max(0.85 * ts, 0.9 * fuzz.token_set_ratio(norm(t), full) / 100
                    if len(norm(t).split()) >= 2 else 0.0)
        return s

    s = one(q_artist, q_title)
    if q_artist:  # бывает «Название - Исполнитель»
        s = max(s, one(q_title, q_artist) - 0.05)
    s += duration_adjust(q_dur, c_dur)
    if variants(f"{q_artist or ''} {q_title}") != variants(c_title):
        s -= 0.15
    if not q_artist and (not q_dur or not c_dur or abs(q_dur - c_dur) > 3):
        s = min(s, 0.8)  # только название и длительность не совпала — без проверки человеком не берём
    return max(0.0, min(1.0, s))


def parse_tg(performer: str | None, title: str | None, file_name: str | None,
             caption: str | None) -> tuple[str | None, str | None, str]:
    """Достать (исполнитель, название, источник) из того, что есть у поста.

    Источник: tags | title | filename | caption | none.
    """
    p, t = clean(performer), clean(title)
    # мусорные теги: исполнитель «Unknown», название = имя файла и т.п.
    if p.lower() in {"unknown", "unknown artist", "неизвестен", "неизвестный исполнитель", "various artists", "va"}:
        p = ""
    if t and AUDIO_EXT.search(title or ""):
        t = ""
    if p and t:
        return p, t, "tags"

    def split(s: str) -> tuple[str | None, str | None]:
        s = TRACK_NO.sub("", clean(s))
        parts = [x.strip() for x in SPLIT_DASH.split(s, maxsplit=1) if x.strip()]
        if len(parts) == 2:
            return parts[0], parts[1]
        if s:
            return None, s
        return None, None

    if t:
        a2, t2 = split(t)
        if a2:
            return a2, t2, "title"
        if p:
            return p, t, "tags"
    if file_name:
        a2, t2 = split(file_name)
        if a2:
            return a2, t2, "filename"
        if t2 and not p and not t:
            fallback = (None, t2, "filename")
        else:
            fallback = None
    else:
        fallback = None
    if caption:
        first = next((ln for ln in caption.splitlines() if clean(ln)), "")
        a2, t2 = split(first)
        if a2:
            return a2, t2, "caption"
    if t:
        return (p or None), t, "tags"
    if fallback:
        return fallback
    return None, None, "none"


def is_weak(artist: str | None, title: str | None, source: str) -> bool:
    """Мало данных: без распознавания по звуку угадать будет трудно."""
    return source == "none" or not title or (not artist and len(norm(title).split()) < 3)


def fmt_duration(sec: int | float | None) -> str:
    if not sec:
        return "?:??"
    sec = int(round(sec))
    return f"{sec // 60}:{sec % 60:02d}"
