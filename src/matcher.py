from __future__ import annotations

import re
from rapidfuzz import fuzz

from src.apple_client import AppleMusicClient
from src.models import (
    AppleSongCandidate,
    MatchResult,
    MatchStatus,
    YandexTrack,
)

# Если этих тегов не было в исходном треке, но они есть в выдаче Apple Music — штрафуем
VERSION_MODIFIERS = (
    "remix",
    "rmx",
    "live",
    "karaoke",
    "instrumental",
    "cover",
    "tribute",
    "slowed",
    "sped up",
    "nightcore",
    "acoustic",
    "акустика",
    "ремикс",
    "кавер",
    "караоке",
    "инструментал",
)

NOISE_PATTERNS = [
    r"\b(?:feat|ft)\.?\s+[^)\]]+",
    r"\[(?:official\s+audio|official\s+video|lyrics?|hd|hq)\]",
    r"\((?:official\s+audio|official\s+video|lyrics?|hd|hq)\)",
    r"\bremastered\s*\d*\b",
    r"\bdeluxe\s+edition\b",
]

RU_TO_LATIN_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

# В зарубежных сторах (tr, us и т.д.) многие русские артисты записаны латиницей
ARTIST_ALIASES = {
    "скриптонит": "skryptonite",
    "монеточка": "monetochka",
    "земфира": "zemfira",
    "кино": "kino",
    "макс корж": "max korzh",
    "баста": "basta",
    "мумий тролль": "mumiy troll",
    "би 2": "bi 2",
    "сплин": "splean",
    "король и шут": "korol i shut",
    "моргенштерн": "morgenshtern",
    "фараон": "pharaoh",
    "элджей": "allj",
    "пошлая молли": "poshlaya molly",
    "дайте танк": "daite tank",
    "молчат дома": "molchat doma",
    "сироткин": "sirotkin",
    "три дня дождя": "tri dnya dozhdya",
}


def normalize_text(text: str, strip_brackets: bool = False) -> str:
    if not text:
        return ""
    s = text.lower().replace("ё", "е")
    for pattern in NOISE_PATTERNS:
        s = re.sub(pattern, " ", s, flags=re.IGNORECASE)
    if strip_brackets:
        s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def transliterate(text: str) -> str:
    s = normalize_text(text)
    for ru_alias, en_alias in ARTIST_ALIASES.items():
        if ru_alias in s:
            s = s.replace(ru_alias, en_alias)
    return "".join(RU_TO_LATIN_MAP.get(ch, ch) for ch in s)


def has_cyrillic(text: str) -> bool:
    return bool(re.search(r"[а-яА-ЯёЁ]", text))


def best_string_similarity(a: str, b: str, use_token_set: bool = False) -> float:
    na = normalize_text(a)
    nb = normalize_text(b)
    if not na or not nb:
        return 0.0

    scorer = fuzz.token_set_ratio if use_token_set else fuzz.ratio
    direct = float(scorer(na, nb))
    if not use_token_set:
        direct = max(direct, float(fuzz.token_sort_ratio(na, nb)) * 0.95)

    if has_cyrillic(a) != has_cyrillic(b):
        ta = transliterate(na)
        tb = transliterate(nb)
        trans_score = float(scorer(ta, tb))
        return max(direct, trans_score)

    return direct


def score_candidate(ym_track: YandexTrack, cand: AppleSongCandidate) -> tuple[float, str]:
    notes: list[str] = []

    full_title_sim = best_string_similarity(ym_track.full_title, cand.title)
    base_title_sim = best_string_similarity(
        normalize_text(ym_track.title, strip_brackets=True),
        normalize_text(cand.title, strip_brackets=True),
    )
    title_sim = max(full_title_sim, base_title_sim * 0.96)
    title_points = (title_sim / 100.0) * 45.0

    ym_combined_lower = f"{ym_track.full_title} {ym_track.artists_str}".lower().replace("ё", "е")
    cand_combined_lower = f"{cand.title} {cand.artist_name} {cand.album_name}".lower().replace("ё", "е")

    penalty = 0.0
    for mod in VERSION_MODIFIERS:
        in_source = mod in ym_combined_lower
        in_cand = mod in cand_combined_lower
        if in_cand and not in_source:
            penalty += 30.0
            notes.append(f"штраф за '{mod}'")
        elif in_source and not in_cand and mod in ("remix", "ремикс", "live", "instrumental", "slowed"):
            penalty += 18.0
            notes.append(f"нет '{mod}'")

    artist_sim = best_string_similarity(
        ym_track.artists_str, cand.artist_name, use_token_set=True
    )
    if ym_track.primary_artist:
        primary_sim = best_string_similarity(
            ym_track.primary_artist, cand.artist_name, use_token_set=True
        )
        artist_sim = max(artist_sim, primary_sim * 0.95)
    artist_points = (artist_sim / 100.0) * 35.0

    duration_points = 8.0
    if ym_track.duration_ms and cand.duration_ms:
        diff_sec = abs(ym_track.duration_ms - cand.duration_ms) / 1000.0
        if diff_sec <= 3.0:
            duration_points = 15.0
        elif diff_sec <= 7.0:
            duration_points = 12.0
        elif diff_sec <= 15.0:
            duration_points = 6.0
        elif diff_sec <= 25.0:
            duration_points = 0.0
        else:
            duration_points = -12.0
            notes.append(f"разница длит. {int(diff_sec)}с")

    bonus_points = 0.0
    if ym_track.album and cand.album_name:
        album_sim = best_string_similarity(ym_track.album, cand.album_name)
        if album_sim >= 80:
            bonus_points += 3.5
    if ym_track.year and cand.release_year:
        if abs(ym_track.year - cand.release_year) <= 1:
            bonus_points += 1.5

    total_score = max(0.0, min(100.0, title_points + artist_points + duration_points + bonus_points - penalty))
    return total_score, ", ".join(notes)


def build_search_queries(track: YandexTrack) -> list[str]:
    queries: list[str] = []

    q1 = f"{track.primary_artist} {track.full_title}".strip()
    if q1:
        queries.append(q1)

    clean_title = normalize_text(track.title, strip_brackets=True)
    clean_artist = normalize_text(track.primary_artist, strip_brackets=True)
    q2 = f"{clean_artist} {clean_title}".strip()
    if q2 and q2.lower() not in [q.lower() for q in queries]:
        queries.append(q2)

    if has_cyrillic(clean_artist):
        translit_artist = transliterate(clean_artist)
        q3 = f"{translit_artist} {clean_title}".strip()
        if q3 and q3.lower() not in [q.lower() for q in queries]:
            queries.append(q3)

    return queries


async def match_track_in_apple_music(
    ym_track: YandexTrack,
    apple_client: AppleMusicClient,
    threshold: float = 75.0,
) -> MatchResult:
    queries = build_search_queries(ym_track)
    best_candidate: AppleSongCandidate | None = None
    best_score: float = -1.0
    best_notes: str = ""
    seen_ids: set[str] = set()

    for query in queries:
        candidates = await apple_client.search_songs(query, limit=10)
        for cand in candidates:
            if cand.apple_id in seen_ids:
                continue
            seen_ids.add(cand.apple_id)

            score, notes = score_candidate(ym_track, cand)
            if score > best_score:
                best_score = score
                best_candidate = cand
                best_notes = notes

        if best_score >= threshold:
            break

    if best_candidate is None or best_score < 55.0:
        return MatchResult(
            ym_track=ym_track,
            status=MatchStatus.NOT_FOUND,
            apple_song=best_candidate,
            score=max(0.0, best_score),
            notes=best_notes or "Совпадений не найдено",
        )

    if best_score >= threshold:
        return MatchResult(
            ym_track=ym_track,
            status=MatchStatus.MATCHED,
            apple_song=best_candidate,
            score=best_score,
            notes=best_notes,
        )

    return MatchResult(
        ym_track=ym_track,
        status=MatchStatus.AMBIGUOUS,
        apple_song=best_candidate,
        score=best_score,
        notes=best_notes or f"Ниже порога ({threshold})",
    )
