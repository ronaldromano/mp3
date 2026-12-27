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
        return TrackInfo(
            title=canonical_title(_clean_field(self.title)),
            artist=canonical_artist(_clean_field(self.artist)),
            album=canonical_title(_clean_field(self.album)),
            album_artist=canonical_artist(_clean_field(self.album_artist)),
            genre=canonical_genre(_clean_field(self.genre)),
            year=_clean_year(self.year),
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


def is_placeholder(value: str) -> bool:
    text = " ".join((value or "").replace("_", " ").replace("\x00", " ").split()).strip(" -_")
    return (not text) or text.lower() in PLACEHOLDER_VALUES or bool(PLACEHOLDER_PATTERN.match(text))


def _clean_field(value: str) -> str:
    text = " ".join((value or "").replace("_", " ").replace("\x00", " ").split()).strip(" -_")
    previous = None
    while text and text != previous:
        previous = text
        text = DOWNLOAD_TAIL.sub("", text).strip(" -_")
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
