from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .normalize import canonical_artist, canonical_genre, canonical_title


PLACEHOLDER_VALUES = {
    "",
    "-",
    "n/a",
    "na",
    "none",
    "null",
    "unknown",
    "unknown artist",
    "unknown album",
    "unknown title",
    "artista desconocido",
    "album desconocido",
    "álbum desconocido",
    "titulo desconocido",
    "título desconocido",
    "sin titulo",
    "sin título",
    "untitled",
    "track",
    "pista",
    "audio track",
    "various",
    "various artists",
    "varios",
    "varios artistas",
    "other",
    "otro",
}
PLACEHOLDER_PATTERN = re.compile(
    r"^(?:track|pista|audio track|untitled|unknown|nuevo|new)\s*\d*$", re.IGNORECASE
)


@dataclass
class TrackInfo:
    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    genre: str = ""
    year: str = ""
    track_number: str = ""
    cover_url: str = ""
    source: str = ""
    verified: bool = False
    has_cover: bool = False

    def cleaned(self) -> TrackInfo:
        title_text, album_from_title, year_from_title = split_title_metadata(self.title)
        album = canonical_title(_clean_field(self.album)) or canonical_title(album_from_title)
        year = _clean_year(self.year) or year_from_title
        return TrackInfo(
            title=canonical_title(_clean_field(title_text)),
            artist=canonical_artist(_clean_field(self.artist)),
            album=album,
            album_artist=canonical_artist(_clean_field(self.album_artist)),
            genre=canonical_genre(_clean_field(self.genre)),
            year=year,
            track_number=_clean_track(self.track_number),
            cover_url=self.cover_url.strip(),
            source=self.source,
            verified=self.verified,
            has_cover=self.has_cover,
        )

    def is_complete(self) -> bool:
        data = self.cleaned()
        return bool(data.title and data.artist and data.album and data.genre and data.year)

    def field_map(self) -> dict[str, str]:
        data = self.cleaned()
        return {
            "título": data.title,
            "artista": data.artist,
            "álbum": data.album,
            "género": data.genre,
            "año": data.year,
        }

    def missing_fields(self) -> list[str]:
        return [name for name, value in self.field_map().items() if not value]

    def completed_fields(self, before: TrackInfo) -> list[str]:
        previous = before.field_map()
        current = self.field_map()
        return [
            name
            for name, value in current.items()
            if value and value != previous.get(name, "")
        ]


@dataclass
class PlannedChange:
    path: Path
    current: TrackInfo
    proposed: TrackInfo
    new_filename: str
    lookup_used: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def will_rename(self) -> bool:
        return self.new_filename != self.path.name


DOWNLOAD_TAIL = re.compile(
    r"(?:\.(?:flv|mp4|mkv|avi|webm)|"
    r"\s*[-–—]\s*(?:128|160|192|224|256|320))$",
    re.IGNORECASE,
)
BITRATE_TITLES = {"128", "160", "192", "224", "256", "320"}
BIDI_MARKS = dict.fromkeys(map(ord, "\u200e\u200f\u202a\u202b\u202c\u202d\u202e"), None)
QUALITY_TAIL = re.compile(
    r"(?:\s*[-–—|]\s*|\s+)\b(?:hd|hq|4k|1080p|720p|480p|360p)\b\s*$",
    re.IGNORECASE,
)
QUALITY_BEFORE_EXTRA = re.compile(
    r"\s+\b(?:hd|hq|4k|1080p|720p|480p|360p)\b(?=\s*[\(\[])",
    re.IGNORECASE,
)
SUBTITLE_TAIL = re.compile(
    r"\s*[\(\[]?\s*subtitul\w*(?:\s+en)?(?:\s+espa[nñ]ol|\s+ingl[eé]s|\s+y|\s+and)*[\)\]]?\s*$",
    re.IGNORECASE,
)
ALBUM_YEAR_TAIL = re.compile(
    r"\s*[\(\[]\s*([^\)\],]+?)\s*,\s*((?:19|20)\d{2})\s*[\)\]]\s*$"
)
YEAR_TAIL = re.compile(r"\s*[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]\s*$")
VERSION_IN_PAREN = re.compile(
    r"\b(remix|mix|live|vivo|directo|feat|ft|featuring|version|versi[oó]n|edit|"
    r"acoustic|ac[uú]stic[oa]|in[eé]dita|take|unplugged|demo|extended|club)\b",
    re.IGNORECASE,
)


def clean_download_text(value: str) -> str:
    """Quita del nombre lo que no es la canción: HD, 4K, subtítulos, bitrate y marcas raras."""
    text = (value or "").translate(BIDI_MARKS).replace("_", " ").replace("\x00", " ")
    text = " ".join(text.split()).strip(" -_")
    previous = None
    while text and text != previous:
        previous = text
        text = DOWNLOAD_TAIL.sub("", text).strip(" -_")
        text = SUBTITLE_TAIL.sub("", text).strip(" -_")
        text = QUALITY_BEFORE_EXTRA.sub("", text).strip(" -_")
        text = QUALITY_TAIL.sub("", text).strip(" -_")
    return text


def split_title_metadata(title: str) -> tuple[str, str, str]:
    """Separa el título de un álbum y un año que vengan pegados al nombre.

    'Te Diré (300 Millones, 1981) Hd' queda como título 'Te Diré', álbum
    '300 Millones' y año '1981'. Un remix, un directo o un mix se quedan
    en el título porque forman parte de la versión.
    """
    text = clean_download_text(title)
    album = ""
    year = ""
    match = ALBUM_YEAR_TAIL.search(text)
    if match and not VERSION_IN_PAREN.search(match.group(1)):
        album = match.group(1).strip(" -_")
        year = match.group(2)
        text = text[:match.start()].strip(" -_")
    else:
        match = YEAR_TAIL.search(text)
        if match and not VERSION_IN_PAREN.search(text[match.start():]):
            year = match.group(1)
            text = text[:match.start()].strip(" -_")
    return text, album, year


def dirty_song_name(title: str, artist: str = "") -> str:
    """Motivo por el que el nombre todavía no puede quedar así."""
    raw_title = " ".join((title or "").translate(BIDI_MARKS).split()).strip()
    raw_artist = " ".join((artist or "").translate(BIDI_MARKS).split()).strip()
    clean_title, album, year = split_title_metadata(raw_title)
    if is_bitrate_title(raw_title):
        return f"el título quedó '{raw_title}', que es el bitrate y no el nombre de la canción"
    if re.search(r"\b(?:hd|hq|4k|1080p|720p|480p|360p)\b", raw_title, re.IGNORECASE):
        return "el título todavía incluye HD, 4K u otra marca de descarga"
    if re.search(r"subtitul", raw_title, re.IGNORECASE):
        return "el título todavía incluye el aviso de subtítulos"
    if album or (year and clean_title != clean_download_text(raw_title)):
        return "el título todavía incluye el álbum o el año"
    if raw_artist and clean_download_text(raw_artist) != raw_artist:
        return "el cantante todavía incluye una marca de descarga"
    return ""


def is_bitrate_title(value: str) -> bool:
    text = " ".join((value or "").replace("\x00", " ").split()).strip(" -_")
    return text in BITRATE_TITLES


def is_placeholder(value: str) -> bool:
    text = " ".join((value or "").replace("_", " ").replace("\x00", " ").split()).strip(" -_")
    if text in BITRATE_TITLES:
        return True
    return (not text) or text.lower() in PLACEHOLDER_VALUES or bool(PLACEHOLDER_PATTERN.match(text))


def bad_identity(path_name: str, title: str, artist: str) -> str:
    """Devuelve el motivo si el título o el cantante quedaron con el nombre de descarga."""
    clean_title = " ".join((title or "").translate(BIDI_MARKS).split()).strip()
    clean_artist = " ".join((artist or "").translate(BIDI_MARKS).split()).strip()
    stem = Path(path_name).stem.translate(BIDI_MARKS)
    stem = DOWNLOAD_TAIL.sub("", stem).strip(" -_")
    dirty = dirty_song_name(title, artist)
    if dirty:
        return dirty
    if is_bitrate_title(clean_title):
        return f"el título quedó '{clean_title}', que es el bitrate y no el nombre de la canción"
    if clean_artist and stem and clean_artist.casefold() == stem.casefold():
        return "el cantante conserva el nombre completo del archivo"
    if clean_artist and re.search(r"\s[-–—]\s", clean_artist) and clean_title and clean_title.casefold() in clean_artist.casefold():
        return "el cantante todavía incluye el título de la canción"
    return ""


def _clean_field(value: str) -> str:
    text = clean_download_text(value)
    if is_placeholder(text):
        return ""
    return text


def _clean_year(value: str) -> str:
    match = re.search(r"(19|20)\d{2}", value or "")
    if match:
        year = match.group(0)
        if 1900 <= int(year) <= 2100:
            return year
    return ""


def _clean_track(value: str) -> str:
    match = re.match(r"\s*0*(\d{1,3})", value or "")
    if not match or match.group(1) == "0":
        return ""
    return match.group(1)
