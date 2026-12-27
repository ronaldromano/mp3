"""Normaliza mayúsculas para que el mismo género o cantante no aparezca dos veces."""
from __future__ import annotations

import re
import unicodedata

# Grafías que no deben pasar a minúsculas.
KEEP_NAMES = {
    "ac/dc": "AC/DC",
    "a-ha": "a-ha",
    "bts": "BTS",
    "cnco": "CNCO",
    "*nsync": "*NSYNC",
    "nsync": "*NSYNC",
    "p!nk": "P!nk",
    "pink": "P!nk",
    "k-pop": "K-Pop",
    "dj": "DJ",
}

SMALL_WORDS = {
    "a", "al", "and", "con", "da", "de", "del", "do", "dos", "e", "el",
    "en", "la", "las", "los", "of", "the", "y",
}

# Un solo nombre por género. La clave va sin tildes y en minúsculas.
GENRE_CANON = {
    "pop": "Pop",
    "pop en espanol": "Pop en español",
    "latin": "Música latina",
    "musica latina": "Música latina",
    "rock": "Rock",
    "salsa y tropical": "Salsa y Tropical",
    "urbano latino": "Urbano latino",
    "latin urban": "Urbano latino",
    "dance": "Dance",
    "alternativa": "Alternativa",
    "alternative": "Alternativa",
    "alternativa y rock en espanol": "Alternativa y rock en español",
    "hip hop": "Hip-Hop/Rap",
    "hip-hop": "Hip-Hop/Rap",
    "hip hop/rap": "Hip-Hop/Rap",
    "hip-hop/rap": "Hip-Hop/Rap",
    "rap": "Hip-Hop/Rap",
    "musica mexicana": "Música mexicana",
    "country": "Country",
    "electronica": "Electrónica",
    "electronic": "Electrónica",
    "hard rock": "Hard rock",
    "banda sonora": "Banda sonora",
    "soundtrack": "Banda sonora",
    "r&b": "R&B/Soul",
    "r&b/soul": "R&B/Soul",
    "soul": "R&B/Soul",
    "baladas y boleros": "Baladas y Boleros",
    "cantautores": "Cantautores",
    "america del sur": "América del Sur",
    "clasica": "Clásica",
    "classical": "Clásica",
    "house": "House",
    "neo soul": "Neo soul",
    "raices": "Raíces",
    "reggae": "Reggae",
    "blues": "Blues",
    "sertanejo": "Sertanejo",
    "folk alternativo": "Folk alternativo",
    "jazz": "Jazz",
    "disco": "Disco",
    "mpb": "MPB",
    "musicas del mundo": "Músicas del mundo",
    "world": "Músicas del mundo",
    "k-pop": "K-Pop",
    "musica para ninos": "Música para niños",
    "alternativa para adultos": "Alternativa para adultos",
    "axe": "Axé",
    "metal": "Metal",
    "contemporanea para adultos": "Contemporánea para adultos",
    "crossover clasico": "Crossover clásico",
    "country tradicional": "Country tradicional",
    "rock: independiente": "Rock: Independiente",
    "anime": "Anime",
    "mandopop": "Mandopop",
    "c-pop": "C-Pop",
    "worldbeat": "Worldbeat",
    "folk": "Folk",
}


def fold_key(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text or "")
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return " ".join(plain.casefold().split())


def canonical_genre(value: str) -> str:
    """Deja un solo género, con la misma escritura aunque antes cambiara la caja."""
    text = " ".join((value or "").replace("\x00", " ").split()).strip(" -_")
    if not text:
        return ""
    parts = [part.strip() for part in re.split(r"\s*[;|]\s*", text) if part.strip()]
    if len(parts) > 1 and len({fold_key(part) for part in parts}) == 1:
        text = parts[0]
    elif len(parts) > 1:
        text = parts[0]
    key = fold_key(text).replace("/", " ").replace("-", " ")
    key = " ".join(key.split())
    if fold_key(text) in GENRE_CANON:
        return GENRE_CANON[fold_key(text)]
    if key in GENRE_CANON:
        return GENRE_CANON[key]
    return sentence_case(text)


def canonical_name(value: str) -> str:
    """Cada palabra empieza en mayúscula. Así 'KAROL G' y 'karol g' quedan iguales."""
    text = " ".join((value or "").replace("\x00", " ").split()).strip(" -_")
    if not text:
        return ""
    kept = KEEP_NAMES.get(fold_key(text))
    if kept:
        return kept
    words = text.split(" ")
    fixed = [_canonical_word(word, index == 0) for index, word in enumerate(words)]
    return " ".join(fixed)


def canonical_artist(value: str) -> str:
    """Nombre de cantante con la misma regla de mayúsculas. No aplica alias locales."""
    return canonical_name(value)


def canonical_title(value: str) -> str:
    """Normaliza títulos y álbumes con la misma regla que los nombres."""
    return canonical_name(value)


def sentence_case(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    return text[:1].upper() + text[1:].lower()


def _canonical_word(word: str, first: bool) -> str:
    kept = KEEP_NAMES.get(fold_key(word))
    if kept:
        return kept
    if "/" in word:
        return "/".join(_canonical_word(part, True) for part in word.split("/"))
    lower = word.casefold()
    if not first and lower in SMALL_WORDS:
        return lower
    chars = list(word.lower())
    for index, char in enumerate(chars):
        if char.isalpha():
            chars[index] = char.upper()
            break
    return "".join(chars)


def artist_key(name: str) -> str:
    return "".join(ch for ch in fold_key(name) if ch.isalnum())
